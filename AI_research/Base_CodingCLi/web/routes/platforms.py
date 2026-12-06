"""Authenticated publishing, explicit replies, and opt-in post-publication comments."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, File, Form, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from web import audit
from web.deps import require_admin, require_editor, require_viewer
from web.models import ApiError
from web.services import bilibili, platform_manager as manager
from web.services import platform_analytics as analytics

router = APIRouter(prefix="/api/platforms/bilibili", tags=["platforms"])


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CredentialIn(Input):
    credentials: dict


class FirstCommentIn(Input):
    enabled: bool = False
    text: str = Field(default="", max_length=1000)
    pin: bool = False


class PublishWindowIn(Input):
    enabled: bool = True
    start: int = Field(default=8, ge=0, le=23)
    end: int = Field(default=23, ge=1, le=24)
    spacing: int = Field(default=30, ge=5, le=180)


class RestrictedCommentIn(Input):
    enabled: bool = False
    text: str = Field(default="", max_length=1000)
    pin: bool = True


class SettingsIn(Input):
    auto_upload: bool
    sync_comments: bool
    tid: int = Field(ge=0, le=65535)
    tid_by_matrix: dict[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,23}$")], Annotated[int, Field(ge=1, le=65535)]] | None = Field(
        default=None, description="按矩阵指定投稿分区；未列出的矩阵用默认分区 tid。省略时保留原设置。")
    creation_statement: int | None = Field(
        default=None, description="默认创作声明：0=不标注，1=包含 AI 生成内容，3=内容含营销信息，4=个人观点，仅供参考。省略时保留原设置。")
    first_comment: FirstCommentIn = Field(default_factory=FirstCommentIn)
    publish_window: PublishWindowIn | None = Field(
        default=None, description="自动投稿的公开时段；时段外完成的成片定时到下一个时段公开。省略时保留原设置。")
    restricted_comment: RestrictedCommentIn | None = Field(
        default=None, description="稿件因评论区商业推广被限流时：删掉本账号带站外链接的评论，换上这条引导评论（不可带站外链接）。省略时保留原设置。")


class UploadIn(Input):
    account_uid: str = Field(default="", max_length=64)
    render_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=80)
    description: str = Field(max_length=2000)
    tags: list[str] = Field(min_length=1, max_length=10)
    tid: int = Field(ge=1, le=65535)
    creation_statement: int | None = Field(default=None, description="创作声明：0=不标注，1=包含 AI 生成内容，3=内容含营销信息，4=个人观点，仅供参考。省略时继承账号默认。")
    first_comment: FirstCommentIn | None = Field(default=None, description="省略或为 null 时继承账号默认首评；enabled=false 明确关闭本次首评。")


class VideoIn(Input):
    bvid: str = Field(pattern=r"^BV[0-9A-Za-z]{10}$")


class CoverPathsIn(Input):
    account_uid: str = Field(min_length=1, max_length=64)
    cover_4x3: str = Field(min_length=1, max_length=4096)
    cover_16x9: str = Field(min_length=1, max_length=4096)


class CoverUpdateIn(Input):
    account_uid: str = Field(min_length=1, max_length=64)


@router.get('/covers/{render_id}')
def covers_preview(render_id: str, user=Depends(require_viewer)) -> dict:
    from web.services import bilibili_covers
    render, _, _ = call(manager.eligible, render_id)
    return call(bilibili_covers.preview, render)


@router.put('/covers/{render_id}/paths')
def covers_paths(render_id: str, body: CoverPathsIn, user=Depends(require_editor)) -> dict:
    from web.services import bilibili_covers
    if body.account_uid != call(manager.uid):
        raise HTTPException(409, detail=ApiError.make('account_changed', '平台账号已改变。'))
    call(manager.eligible, render_id)
    result = call(bilibili_covers.import_paths, render_id, {'4x3': body.cover_4x3, '16x9': body.cover_16x9})
    audit.log('bilibili_cover_assets', user=user['username'], target=render_id)
    return result


@router.post('/covers/{render_id}/{ratio}')
async def cover_file(render_id: str, ratio: str, account_uid: str = Form(...),
                     file: UploadFile = File(...), user=Depends(require_editor)) -> dict:
    from web.services import bilibili_covers
    if account_uid != call(manager.uid):
        raise HTTPException(409, detail=ApiError.make('account_changed', '平台账号已改变。'))
    call(manager.eligible, render_id)
    data = await file.read(bilibili_covers.MAX_BYTES + 1)
    await file.close()
    result = call(bilibili_covers.save, render_id, {ratio: data})
    audit.log('bilibili_cover_asset', user=user['username'], target=render_id, details={'ratio': ratio})
    return result


@router.post('/uploads/{task_id}/covers')
def update_covers(task_id: str, body: CoverUpdateIn, user=Depends(require_editor)) -> dict:
    from web.services import bilibili_covers
    result = call(bilibili_covers.update_published, task_id, body.account_uid)
    audit.log('bilibili_cover_edit', user=user['username'], target=task_id, result=result['status'])
    return result


class SyncIn(VideoIn):
    page: int = Field(default=1, ge=1, le=1000)
    root: str = Field(default="", pattern=r"^[0-9]*$")


class CommentIn(Input):
    draft: str = Field(default="", max_length=1000)
    handled: bool = False


class ReplyIn(Input):
    text: str = Field(min_length=1, max_length=1000)


def call(action, *args, **kwargs):
    try:
        return action(*args, **kwargs)
    except bilibili.BilibiliError as exc:
        raise HTTPException(409, detail=ApiError.make("platform_unavailable", str(exc))) from exc


@router.get("")
def overview(user=Depends(require_viewer)) -> dict:
    return call(manager.overview)


class AnalyticsSettingsIn(Input):
    enabled: bool


@router.get("/analytics")
def analytics_cache(period: int = Query(default=7), q: str = Query(default="", max_length=200),
                    scope: str = Query(default="all", pattern="^(all|workflow)$"),
                    matrix: str = Query(default="", max_length=200),
                    sort: str = Query(default="date", pattern="^(date|view|favorite_rate)$"),
                    page: int = Query(default=1, ge=1, le=10000), size: int = Query(default=25, ge=1, le=100),
                    user=Depends(require_viewer)) -> dict:
    if period not in (7, 30):
        raise HTTPException(422, detail=ApiError.make("invalid_period", "仅支持近7天或近30天。"))
    return call(analytics.cached, period=period, query=q, scope=scope, matrix=matrix, sort=sort, page=page, size=size)


@router.get("/analytics/videos/{bvid}")
def analytics_detail(bvid: str, days: int = Query(default=30), user=Depends(require_viewer)) -> dict:
    if not bilibili.BV.fullmatch(bvid) or days not in (7, 30):
        raise HTTPException(422, detail=ApiError.make("invalid_video", "请使用有效的BV号和7/30天范围。"))
    return call(analytics.detail, bvid, days)


@router.post("/analytics/sync", status_code=202)
def analytics_sync(user=Depends(require_editor)) -> dict:
    return call(analytics.request_sync)


@router.put("/analytics/settings")
def analytics_settings(body: AnalyticsSettingsIn, user=Depends(require_admin)) -> dict:
    try:
        result = call(analytics.set_enabled, body.enabled)
    except (ValueError, RuntimeError, OSError) as exc:
        raise HTTPException(409, detail=ApiError.make("analytics_unavailable", "采集设置未能完成，请检查独立调度器状态。")) from exc
    audit.log("platform_analytics_settings", user=user["username"], target="bilibili", result=str(body.enabled))
    return result


@router.get("/categories")
def categories(user=Depends(require_viewer)) -> dict:
    return call(manager.categories)


@router.post("/login")
def login(user=Depends(require_admin)) -> dict:
    return call(bilibili.start_login, manager.directory() / "login.json")


@router.post("/login/poll")
def login_poll(user=Depends(require_admin)) -> dict:
    result = call(bilibili.poll_login, manager.directory() / "login.json")
    if result["status"] == "done":
        call(manager.connect, result.pop("credentials"))
        (manager.directory() / "login.json").unlink(missing_ok=True)
        audit.log("platform_connect", user=user["username"], target="bilibili")
    return result


@router.post("/credentials")
def import_credentials(body: CredentialIn, user=Depends(require_admin)) -> dict:
    result = call(manager.connect, body.credentials)
    audit.log("platform_connect", user=user["username"], target="bilibili")
    return result


@router.post("/verify")
def verify(user=Depends(require_admin)) -> dict:
    return call(manager.verify)


@router.delete("/account")
def disconnect(user=Depends(require_admin)) -> dict:
    call(manager.disconnect)
    audit.log("platform_disconnect", user=user["username"], target="bilibili")
    return {"connected": False}


@router.put("/settings")
def settings(body: SettingsIn, user=Depends(require_admin)) -> dict:
    if body.auto_upload:
        call(manager.uid)
        if body.tid < 1 or not bilibili.biliup_binary():
            raise HTTPException(409, detail=ApiError.make("platform_not_ready", "自动投稿需要连接账号、安装 biliup 并选择默认投稿分区。"))
    patch = body.model_dump(exclude_unset=True)
    if patch.get("creation_statement") is None:
        patch.pop("creation_statement", None)
    else:
        patch["creation_statement"] = call(bilibili.clean_creation_statement, body.creation_statement)
    if patch.get("publish_window", 0) is None:
        del patch["publish_window"]
    elif body.publish_window and body.publish_window.start >= body.publish_window.end:
        raise HTTPException(422, detail=ApiError.make("invalid_publish_window", "发布时段的开始时间需早于结束时间。"))
    if patch.get("restricted_comment", 0) is None:
        del patch["restricted_comment"]
    elif "restricted_comment" in patch:
        from web.services import comment_restrictions
        patch["restricted_comment"] = call(comment_restrictions.clean_settings, body.restricted_comment.model_dump())
    if "first_comment" in patch:
        if body.first_comment.enabled:
            call(manager.uid)
        patch["first_comment"] = call(manager.clean_first_comment, body.first_comment.model_dump())
    result = manager.store().save_settings(patch)
    audit.log("platform_settings", user=user["username"], target="bilibili",
              result=str({k: v for k, v in patch.items() if k != "first_comment"}))
    return result


@router.get("/preview/{render_id}")
def preview(render_id: str, user=Depends(require_editor)) -> dict:
    return call(manager.preview, render_id)


@router.put("/first-comment-template")
def first_comment_template(body: FirstCommentIn, user=Depends(require_admin)) -> dict:
    result = call(manager.save_first_comment_template, body.model_dump())
    audit.log("platform_first_comment_template", user=user["username"], target="bilibili")
    return result


@router.post("/uploads", status_code=202)
def enqueue(body: UploadIn, user=Depends(require_editor)) -> dict:
    payload = body.model_dump(exclude={"render_id", "first_comment"})
    if body.first_comment is not None:
        payload["first_comment"] = body.first_comment.model_dump(exclude_unset=True)
    result = call(manager.enqueue, body.render_id, payload)
    audit.log("platform_enqueue", user=user["username"], target=result["id"])
    return result


@router.post("/uploads/{task_id}/cancel")
def cancel(task_id: str, user=Depends(require_editor)) -> dict:
    task = manager.store().get_upload(task_id)
    if not task or task["uid"] != call(manager.uid) or not manager.store().update_upload(task_id, status="CANCELLED", expected="QUEUED"):
        raise HTTPException(409, detail=ApiError.make("cannot_cancel", "只能取消当前账号还在排队的投稿。"))
    return {"status": "CANCELLED"}


@router.get("/uploads/{task_id}")
def upload_task(task_id: str, user=Depends(require_viewer)) -> dict:
    return call(manager.upload_task, task_id)


@router.post("/uploads/{task_id}/reconcile")
def reconcile(task_id: str, body: VideoIn, user=Depends(require_editor)) -> dict:
    return call(manager.reconcile, task_id, body.bvid)


@router.post("/uploads/{task_id}/retry")
def retry(task_id: str, user=Depends(require_editor)) -> dict:
    task = manager.store().get_upload(task_id)
    if not task or task["uid"] != call(manager.uid) or task["status"] not in ("FAILED", "CANCELLED"):
        raise HTTPException(409, detail=ApiError.make("cannot_retry", "只有投稿前检查失败或已取消排队的任务可以重试。"))
    call(manager.eligible, task["render_id"])
    manager.store().update_upload(task_id, status="QUEUED", expected=task["status"])
    return manager.store().get_upload(task_id)


@router.post("/uploads/{task_id}/reupload")
def reupload(task_id: str, user=Depends(require_editor)) -> dict:
    result = call(manager.reupload, task_id)
    audit.log("platform_reupload", user=user["username"], target=task_id)
    return result


@router.post("/uploads/{task_id}/lookup")
def lookup_upload(task_id: str, user=Depends(require_editor)) -> dict:
    return call(manager.lookup_upload, task_id)


@router.post("/uploads/{task_id}/first-comment/retry")
def retry_first_comment(task_id: str, user=Depends(require_editor)) -> dict:
    result = call(manager.retry_first_comment, task_id)
    audit.log("platform_first_comment_retry", user=user["username"], target=task_id)
    return result


@router.post("/uploads/{task_id}/first-comment/pin/retry")
def retry_first_comment_pin(task_id: str, user=Depends(require_editor)) -> dict:
    result = call(manager.retry_first_comment, task_id, pin=True)
    audit.log("platform_first_comment_pin_retry", user=user["username"], target=task_id)
    return result


@router.post("/videos")
def watch(body: VideoIn, user=Depends(require_editor)) -> dict:
    return call(manager.watch, body.bvid)


@router.post("/sync")
def sync(body: SyncIn, user=Depends(require_editor)) -> dict:
    return call(manager.sync, body.bvid, body.page, body.root)


@router.put("/comments/{bvid}/{rpid}")
def edit(bvid: str, rpid: str, body: CommentIn, user=Depends(require_editor)) -> dict:
    owner = call(manager.uid)
    db = manager.store()
    if not db.get_comment(owner, bvid, rpid):
        raise HTTPException(404, detail=ApiError.make("not_found", "评论不存在"))
    db.edit_comment(owner, bvid, rpid, draft=body.draft, handled=body.handled)
    return db.get_comment(owner, bvid, rpid)


@router.post("/comments/{bvid}/{rpid}/reply")
def reply(bvid: str, rpid: str, body: ReplyIn, user=Depends(require_editor)) -> dict:
    if not body.text.strip():
        raise HTTPException(422, detail=ApiError.make("empty_reply", "回复不能为空。"))
    result = call(manager.send_reply, bvid, rpid, body.text.strip())
    audit.log("platform_reply", user=user["username"], target=f"{bvid}/{rpid}", result=result["reply_rpid"])
    return result


@router.post("/restrictions/{bvid}/dismiss")
def dismiss_restriction(bvid: str, user=Depends(require_editor)) -> dict:
    if not bilibili.BV.fullmatch(bvid):
        raise HTTPException(422, detail=ApiError.make("invalid_video", "请使用有效的 BV 号。"))
    from web.services import comment_restrictions
    result = call(comment_restrictions.dismiss, call(manager.uid), bvid)
    audit.log("platform_restriction_dismiss", user=user["username"], target=bvid)
    return result
