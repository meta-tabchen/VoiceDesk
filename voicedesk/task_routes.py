"""Loopback-only local control. Requests cannot select a command, path, or model."""
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, StrictBool
from task_control import TaskController, TaskConflict, TaskUnavailable


class Confirmation(BaseModel):
    confirm: StrictBool


class ProfileSelection(Confirmation):
    profile: str


def create_task_router(controller=None):
    controller = controller or TaskController()
    router = APIRouter(prefix="/api/tasks")

    def local_request(request: Request):
        hosts = {"localhost:18765", "127.0.0.1:18765", "[::1]:18765"}
        if request.headers.get("host", "").lower() not in hosts:
            raise HTTPException(403, "任务控制仅限本机 VoiceDesk。")
        origin = request.headers.get("origin")
        if origin is not None and origin.lower() not in {"http://" + h for h in hosts}:
            raise HTTPException(403, "任务控制仅限本机 VoiceDesk 页面。")

    @router.get("/status")
    def status(request: Request):
        local_request(request)
        return controller.status()

    def perform(request, action, payload):
        local_request(request)
        try:
            return controller.mutate(action, payload.confirm)
        except TaskConflict as e:
            raise HTTPException(409, str(e)) from e
        except (TaskUnavailable, OSError, RuntimeError):
            raise HTTPException(503, "本机任务控制暂不可用，请稍候刷新状态。")

    @router.post("/pause")
    def pause(request: Request, payload: Confirmation):
        return perform(request, "pause", payload)

    @router.post("/resume")
    def resume(request: Request, payload: Confirmation):
        return perform(request, "resume", payload)

    @router.post("/retry")
    def retry(request: Request, payload: Confirmation):
        return perform(request, "retry", payload)

    @router.post("/profile")
    def profile(request: Request, payload: ProfileSelection):
        local_request(request)
        try:
            return controller.set_profile(payload.profile, payload.confirm)
        except TaskConflict as e:
            raise HTTPException(409, str(e)) from e
        except (TaskUnavailable, OSError, RuntimeError):
            raise HTTPException(503, "Selected history profile is temporarily unavailable.")

    return router


router = create_task_router()
