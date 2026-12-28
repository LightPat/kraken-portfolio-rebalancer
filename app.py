from fastapi import FastAPI, HTTPException, Depends, Security
from fastapi.security import APIKeyHeader
from pydantic import BaseModel
import os
import time
from pathlib import Path
from filelock import FileLock, Timeout
from rebalancer import (
    generate_rebalance_plan,
    execute_trades,
    request_cancel_rebalance,
    reset_cancel_rebalance,
    generate_sdca_plan,
    execute_sdca_trade,
    TelegramProgressReporter,
    report_progress,
)
from sheets import (
    update_current_allocations_in_sheet,
    update_sdca_change_in_sheet,
)
from kraken import cancel_open_orders, invalidate_kraken_snapshot

API_KEY_NAME = "X-API-Key"
api_key_header = APIKeyHeader(name=API_KEY_NAME, auto_error=False)


async def get_api_key(api_key: str = Security(api_key_header)):
    """Simple header-based API key check. Uses env var REBALANCER_API_KEY."""
    expected_key = os.getenv("REBALANCER_API_KEY")
    if not expected_key:
        raise HTTPException(
            status_code=500, detail="Server misconfigured - no API key set"
        )
    if api_key is None or api_key != expected_key:
        raise HTTPException(status_code=403, detail="Invalid or missing API key")
    return api_key


REBALANCE_LOCK_FILE = "rebalance.lock"
REBALANCE_LOCK_TIMEOUT_SECONDS = 1

rebalance_lock = FileLock(REBALANCE_LOCK_FILE)

app = FastAPI(
    title="Kraken Portfolio Rebalancer API",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


class PlanResponse(BaseModel):
    total_value_usd: float
    desired_reserve: float
    investable_value: float
    current_stables_total: float
    current_portfolio: dict
    plan: list
    dry_run: bool


class SDCAChangeRequest(BaseModel):
    change_pct: float


class ExecuteProgressRequest(BaseModel):
    chat_id: int | None = None
    message_id: int | None = None


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/updateCurrentAllocations", dependencies=[Depends(get_api_key)])
async def update_current_allocations():
    invalidate_kraken_snapshot()
    return update_current_allocations_in_sheet()


@app.post("/updateSdcaChange", dependencies=[Depends(get_api_key)])
async def update_sdca_change(data: SDCAChangeRequest):
    try:
        update_sdca_change_in_sheet(data.change_pct)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "success", "change_pct": data.change_pct}


@app.get(
    "/rebalance/plan", response_model=PlanResponse, dependencies=[Depends(get_api_key)]
)
async def get_plan():
    return generate_rebalance_plan()


@app.post("/rebalance/execute", dependencies=[Depends(get_api_key)])
async def execute_rebalance(data: ExecuteProgressRequest = ExecuteProgressRequest()):
    """Generate a fresh rebalance plan and execute the trades. Always uses the latest data from Google Sheets + Kraken."""
    progress = TelegramProgressReporter(data.chat_id, data.message_id)
    try:
        with rebalance_lock.acquire(timeout=REBALANCE_LOCK_TIMEOUT_SECONDS):
            reset_cancel_rebalance()
            try:
                plan_data = generate_rebalance_plan(progress=progress)
                trade_plan = plan_data.get("plan", [])

                if not trade_plan:
                    result = {
                        "status": "already_balanced",
                        "message": "Portfolio is already balanced according to targets.",
                        "dry_run": plan_data["dry_run"],
                        "total_value_usd": plan_data["total_value_usd"],
                        "plan_data": plan_data,
                    }
                else:
                    results = execute_trades(trade_plan, progress=progress)
                    result = {
                        "status": "executed",
                        "message": "Rebalance trades executed successfully.",
                        "results": results,
                        "total_value_usd": plan_data["total_value_usd"],
                        "desired_reserve": plan_data["desired_reserve"],
                        "investable_value": plan_data["investable_value"],
                        "current_stables_total": plan_data["current_stables_total"],
                        "dry_run": plan_data["dry_run"],
                        "executed_plan": trade_plan,
                        "plan_data": plan_data,
                    }
            finally:
                report_progress(progress, "Updating sheet…")
                invalidate_kraken_snapshot()
                update_current_allocations_in_sheet()
                report_progress(progress, "Sheet updated.")

        result_text = "\n".join(result.get("results", ["No details returned"]))
        final_text = f"🚀 Rebalance executed!\n\n{result_text}"
        result["progress_reported"] = report_progress(
            progress, final_text, final=True
        )
        return result
    except Timeout:
        age = None
        try:
            lock_path = Path(REBALANCE_LOCK_FILE)
            if lock_path.exists():
                age = int(time.time() - lock_path.stat().st_mtime)
        except Exception:
            age = None
        message = "A rebalance is already running. Please try again later."
        if age is not None:
            message += f" (lock file age: {age}s)"
        reported = report_progress(
            progress, f"❌ {message}", final=True
        )
        raise HTTPException(
            status_code=409,
            detail=message,
            headers={"X-Telegram-Progress-Reported": str(reported).lower()},
        )
    except Exception as exc:
        reported = report_progress(
            progress,
            f"❌ Execute failed: {type(exc).__name__}: {exc}",
            final=True,
        )
        raise HTTPException(
            status_code=500,
            detail=f"{type(exc).__name__}: {exc}",
            headers={"X-Telegram-Progress-Reported": str(reported).lower()},
        ) from exc


@app.get("/sdca/plan", dependencies=[Depends(get_api_key)])
async def get_sdca_plan():
    try:
        return generate_sdca_plan()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/sdca/execute", dependencies=[Depends(get_api_key)])
async def execute_sdca(data: ExecuteProgressRequest = ExecuteProgressRequest()):
    progress = TelegramProgressReporter(data.chat_id, data.message_id)
    try:
        with rebalance_lock.acquire(timeout=REBALANCE_LOCK_TIMEOUT_SECONDS):
            reset_cancel_rebalance()
            result = execute_sdca_trade(progress=progress)
        result_text = "\n".join(result.get("results", ["No details returned"]))
        if result.get("status") == "blocked":
            final_text = f"⏸️ SDCA trade paused.\n\n{result_text}"
        else:
            final_text = f"🚀 SDCA trade complete!\n\n{result_text}"
        result["progress_reported"] = report_progress(
            progress, final_text, final=True
        )
        return result
    except Timeout as exc:
        message = "A rebalance or SDCA trade is already running. Please try again later."
        reported = report_progress(progress, f"❌ {message}", final=True)
        raise HTTPException(
            status_code=409,
            detail=message,
            headers={"X-Telegram-Progress-Reported": str(reported).lower()},
        ) from exc
    except ValueError as exc:
        reported = report_progress(
            progress, f"❌ SDCA execute failed: {type(exc).__name__}: {exc}", final=True
        )
        raise HTTPException(
            status_code=400,
            detail=str(exc),
            headers={"X-Telegram-Progress-Reported": str(reported).lower()},
        ) from exc
    except Exception as exc:
        reported = report_progress(
            progress, f"❌ SDCA execute failed: {type(exc).__name__}: {exc}", final=True
        )
        raise HTTPException(
            status_code=500,
            detail=f"{type(exc).__name__}: {exc}",
            headers={"X-Telegram-Progress-Reported": str(reported).lower()},
        ) from exc


class SignalUpdateRequest(BaseModel):
    signal_text: str


@app.post("/updateTargetsFromSignal", dependencies=[Depends(get_api_key)])
async def update_targets_from_signal(data: SignalUpdateRequest):
    """Parse Telegram signal message and update target allocations in Google Sheet."""
    from sheets import update_targets_from_signal as update_func

    return update_func(data.signal_text)


@app.on_event("shutdown")
async def shutdown_handler():
    """Automatically cancel any running rebalance when you Ctrl+C the server."""
    print("🛑 Server shutdown requested - cancelling running rebalance...")
    request_cancel_rebalance()


@app.post("/rebalance/cancel", dependencies=[Depends(get_api_key)])
async def cancel_rebalance():
    request_cancel_rebalance()
    try:
        cancelled = cancel_open_orders()
        return {
            "status": "cancel_requested",
            "message": "Requested rebalance cancellation and cancelled open orders.",
            "cancelled_order_ids": cancelled,
        }
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Failed to cancel open orders: {e}"
        )
