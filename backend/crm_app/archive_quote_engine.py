"""Authenticated MCP access to the existing admin calculator engine.
No independent pricing formulas and no client-supplied result amounts.
"""
import base64
import hashlib
import json
import os
import subprocess
from pathlib import Path
from urllib.parse import quote as urlquote

from django.contrib.auth import get_user_model
from django.core import signing
from django.db import transaction
from django.http import Http404, HttpResponse
from django.utils import timezone
from django.views.decorators.http import require_GET

from .models import CalculatorQuote
from .public_calculator import calculator_catalog_for_workspace, _next_quote_number
from .tenancy import current_workspace

PREVIEW_SALT = "ceh-archive-quote-preview-v1"
PDF_SALT = "ceh-archive-quote-pdf-v1"
ENGINE_ROOT = Path(os.environ.get("CEH_QUOTE_ENGINE_ROOT", "/opt/ceh-quote-engine"))
PDF_ORIGIN = "https://calc.cehcrm.ru"


def _admin(user):
    if not user.is_admin():
        raise PermissionError("Требуются права администратора калькулятора")


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _engine(data):
    script = ENGINE_ROOT / "scripts" / "archive-quote-engine.mjs"
    if not script.is_file():
        raise ValueError("Штатный движок калькулятора ещё не развёрнут")
    raw = json.dumps(data, ensure_ascii=False, allow_nan=False)
    if len(raw.encode()) > 4_000_000:
        raise ValueError("Слишком большой расчёт")
    try:
        completed = subprocess.run(
            ["node", str(script)], input=raw, text=True, capture_output=True,
            cwd=ENGINE_ROOT, timeout=60, check=False,
            env={"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": "/tmp", "NODE_ENV": "production"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("Штатный калькулятор недоступен или не ответил вовремя") from exc
    if completed.returncode:
        # Engine errors are input validations; cap output and do not expose stack traces.
        raise ValueError("Калькулятор: " + (completed.stderr.strip().splitlines()[-1] if completed.stderr.strip() else "ошибка расчёта")[:300])
    try:
        return json.loads(completed.stdout)
    except ValueError as exc:
        raise ValueError("Движок вернул некорректный результат") from exc


def _catalog(user):
    _admin(user)
    workspace = current_workspace(user)
    record, shower, mirror = calculator_catalog_for_workspace(workspace)
    return workspace, record, shower, mirror


def catalog(user):
    workspace, record, shower, mirror = _catalog(user)
    return {"workspace_id": workspace.pk, "version": record.updated_at.isoformat(),
            "showerCatalog": shower, "mirrorCatalog": mirror}


def _get(user, quote_id, lock=False):
    qs = CalculatorQuote.objects.filter(workspace=current_workspace(user), lead_deleted=False)
    if lock:
        qs = qs.select_for_update()
    record = qs.filter(quote_id=quote_id).first()
    if not record:
        raise ValueError("КП не найдено в текущей компании")
    return record


def _editable(record, expected):
    if record.updated_at.isoformat() != expected:
        raise ValueError("КП изменилось после проверки; перечитайте актуальную версию")
    if record.project_id or record.quote_id.startswith("public-") or hasattr(record, "lead") or record.payload.get("status") == "accepted":
        raise ValueError("Связанное, публичное или принятое КП нельзя менять без отдельного согласования")


def _calc(user, request):
    workspace, record, shower, mirror = _catalog(user)
    # Catalogs and totals always come from authenticated workspace and the engine.
    req = {"positions": request["positions"], "delivery": request.get("delivery"),
           "customer": request.get("customer"), "showerCatalog": shower, "mirrorCatalog": mirror}
    return workspace, record, _engine({"action": "calculate", "request": req})


def preview(user, args):
    _admin(user)
    request = args["request"]
    if args.get("quote_id"):
        old = _get(user, args["quote_id"])
        _editable(old, args.get("expected_updated_at"))
        if old.payload.get("variants") or old.payload.get("manualTotal") is not None or any(item.get("details") for item in old.payload.get("items", []) if isinstance(item, dict)):
            raise ValueError("КП с вариантами или ручной ценой нельзя автоматически пересчитывать")
    workspace, record, result = _calc(user, request)
    token = signing.dumps({
        "user": user.pk, "workspace": workspace.pk, "version": record.updated_at.isoformat(),
        "hash": _hash(request), "total": result["total"], "quote_id": args.get("quote_id"),
        "expected_updated_at": args.get("expected_updated_at"),
    }, salt=PREVIEW_SALT)
    return {"total": result["total"], "quote": result["quote"], "preview_token": token,
            "saved": False}


def save(user, args):
    _admin(user)
    if args.get("confirm") is not True:
        raise ValueError("Подтвердите показанный итог")
    try:
        token = signing.loads(args["preview_token"], salt=PREVIEW_SALT, max_age=900)
    except signing.BadSignature as exc:
        raise ValueError("Предпросмотр устарел или недействителен; рассчитайте заново") from exc
    request = args["request"]
    workspace = current_workspace(user)
    if token["user"] != user.pk or token["workspace"] != workspace.pk or token["hash"] != _hash(request):
        raise ValueError("Предпросмотр относится к другому запросу или компании")
    if token["total"] != args["expected_total"]:
        raise ValueError("Подтверждённая сумма отличается от предпросмотра")
    request_id = "assistant-" + hashlib.sha256(args["preview_token"].encode()).hexdigest()[:32]
    with transaction.atomic():
        type(workspace).objects.select_for_update().get(pk=workspace.pk)
        old_id = token.get("quote_id")
        if not old_id:
            prior = CalculatorQuote.objects.filter(workspace=workspace, quote_id=request_id, lead_deleted=False).first()
            if prior:
                return _summary(prior, reused=True)
        old = _get(user, old_id, lock=True) if old_id else None
        if old:
            _editable(old, token.get("expected_updated_at"))
            if old.payload.get("variants") or old.payload.get("manualTotal") is not None:
                raise ValueError("Ручные цены и варианты требуют специального редактирования")
        _, catalog_record, result = _calc(user, request)
        if catalog_record.updated_at.isoformat() != token["version"] or result["total"] != token["total"]:
            raise ValueError("Цена или каталог изменились; повторите предпросмотр")
        now = timezone.now()
        payload = result["quote"]
        payload.update({"id": old.quote_id if old else request_id,
                        "number": old.number if old else _next_quote_number(workspace),
                        "createdAt": old.quote_created_at.isoformat() if old else now.isoformat(),
                        "updatedAt": now.isoformat(),
                        "status": old.payload.get("status", "new") if old else "new"})
        if old:
            old.payload = payload
            old.updated_by = user
            old.save(update_fields=["payload", "updated_by", "updated_at"])
            saved = old
        else:
            saved = CalculatorQuote.objects.create(
                workspace=workspace, quote_id=request_id, number=payload["number"], payload=payload,
                quote_created_at=now, created_by=user, updated_by=user,
            )
    saved.refresh_from_db()
    return _summary(saved)


def _summary(saved, reused=False):
    from .calculator_leads import quote_summary
    amount, _ = quote_summary(saved.payload)
    return {"saved": True, "reused": reused, "quote_id": saved.quote_id, "number": saved.number,
            "total": str(amount), "updated_at": saved.updated_at.isoformat(),
            "items": len(saved.payload.get("items", []))}


def pdf_link(user, args):
    _admin(user)
    record = _get(user, args["quote_id"])
    token = signing.dumps({"user": user.pk, "workspace": record.workspace_id, "quote_id": record.quote_id,
                           "version": record.updated_at.isoformat()}, salt=PDF_SALT)
    return {"number": record.number, "filename": str(record.number) + ".pdf",
            "download_url": PDF_ORIGIN + "/api/calculator-quote-pdf/" + urlquote(token, safe="") + "/",
            "expires_in_seconds": 600}


@require_GET
def quote_pdf_view(request, token):
    try:
        payload = signing.loads(token, salt=PDF_SALT, max_age=600)
        user = get_user_model().objects.get(pk=payload["user"], is_active=True)
        _admin(user)
        if current_workspace(user).pk != payload["workspace"]:
            raise Http404
        record = _get(user, payload["quote_id"])
        if record.updated_at.isoformat() != payload["version"]:
            raise Http404
        result = _engine({"action": "pdf", "quote": record.payload})
        content = base64.b64decode(result["pdf"], validate=True)
        if not content.startswith(b"%PDF-"):
            raise Http404
        number = "".join(c for c in str(record.number) if c.isdigit()) or "0"
    except (signing.BadSignature, get_user_model().DoesNotExist, ValueError, PermissionError, KeyError):
        raise Http404
    response = HttpResponse(content, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{number}.pdf"'
    response["Cache-Control"] = "private, no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response
