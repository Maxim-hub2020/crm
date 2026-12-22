import base64
import hashlib
import json
import re
from datetime import datetime, time, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.http import JsonResponse
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from rest_framework.test import APIRequestFactory, force_authenticate

from .mcp_oauth import authenticate_mcp_request, canonical_resource


SKILL_ROOT = Path(__file__).resolve().parent / "mcp_skills"
MAX_MCP_FILE_SIZE = 8 * 1024 * 1024


class McpToolError(Exception):
    def __init__(self, payload):
        self.payload = payload
        super().__init__(payload.get("message") or "Операция CRM не выполнена")


def _api_error_payload(status, detail):
    if status in {400, 409, 422}:
        return {
            "error_type": "invalid_input",
            "status": status,
            "message": "CRM отклонила параметры операции. Подключение и доступ остаются активными.",
            "details": detail,
            "retryable": True,
            "connection_active": True,
            "recovery": "Исправьте указанные поля, при необходимости заново прочитайте справочник CRM и повторите исходную операцию.",
        }
    if status == 403:
        return {
            "error_type": "permission_denied",
            "status": status,
            "message": "Текущая роль не разрешает именно эту операцию. Подключение CRM не заблокировано.",
            "details": detail,
            "retryable": False,
            "connection_active": True,
            "recovery": "Не переподключайте CRM. Используйте разрешённую операцию или сообщите, какое конкретно действие требует роли администратора.",
        }
    if status == 404:
        return {
            "error_type": "not_found",
            "status": status,
            "message": "Объект CRM не найден, но подключение остаётся активным.",
            "details": detail,
            "retryable": True,
            "connection_active": True,
            "recovery": "Заново найдите объект через CRM, получите актуальный идентификатор и повторите действие.",
        }
    return {
        "error_type": "temporary_error",
        "status": status,
        "message": "CRM временно не выполнила операцию. Доступ не заблокирован.",
        "details": detail,
        "retryable": status >= 500,
        "connection_active": True,
        "recovery": "Повторите действие один раз с теми же подтверждёнными параметрами; при повторной ошибке сообщите её детали.",
    }

OPENAI_FILE_SCHEMA = {
    "type": "object",
    "properties": {
        "download_url": {"type": "string"},
        "file_id": {"type": "string"},
        "mime_type": {"type": "string"},
        "file_name": {"type": "string"},
    },
    "required": ["download_url", "file_id"],
    "additionalProperties": False,
}

RESOURCE_VIEWSETS = {
    "clients": "ClientViewSet",
    "projects": "ProjectViewSet",
    "payments": "PaymentViewSet",
    "project-comments": "ProjectCommentViewSet",
    "production-plans": "ProductionPlanViewSet",
    "measurement-sheets": "MeasurementSheetViewSet",
    "measurement-scans": "MeasurementScanSessionViewSet",
    "project-statuses": "ProjectStatusViewSet",
    "finance-categories": "FinanceCategoryViewSet",
    "accounts": "AccountViewSet",
    "project-custom-fields": "ProjectCustomFieldViewSet",
    "document-templates": "DocumentTemplateViewSet",
    "tasks": "TaskViewSet",
    "task-templates": "TaskTemplateViewSet",
    "audit-logs": "AuditLogViewSet",
    "users": "UserViewSet",
}


def _resource_enum():
    return sorted(RESOURCE_VIEWSETS)


OAUTH_SCHEME = {"type": "oauth2", "scopes": ["crm.read", "crm.write", "crm.admin"]}

PUBLIC_TECHNOLOGIST_TOOL = "public_shower_technologist_context"

TOOLS = [
    {
        "name": PUBLIC_TECHNOLOGIST_TOOL,
        "title": "Правила публичного технолога душевых",
        "description": "Получить производственные правила CEH CRM и безопасный публичный каталог для проектирования душевой на сайте AMALGAMA. Инструмент не открывает проекты, клиентов, финансы или другие данные CRM.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "crm_profile",
        "title": "Профиль CRM",
        "description": "Показать пользователя и рабочее пространство CRM, с которыми связано текущее подключение.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "outputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "minLength": 1},
                "name": {"type": "string"},
                "email": {"type": "string"},
                "nickname": {"type": "string"},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "_meta": {"openai/profile": True},
    },
    {
        "name": "crm_list",
        "title": "Список объектов CRM",
        "description": "Для tasks доступны фильтры date (день выполнения, для старых задач due_date), city, district, status, project и parent_task (ID основной задачи). В ответе parent_task, parent_title и subtasks с отдельными статусами. Группируйте задачи выбранного дня по городу и району без слияния записей. Показать объекты CRM с фильтрами и правами текущего пользователя.",
        "inputSchema": {"type": "object", "properties": {
            "resource": {"type": "string", "enum": _resource_enum()},
            "filters": {"type": "object", "additionalProperties": True},
        }, "required": ["resource"], "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "crm_resolve_project",
        "title": "Определить проект CRM",
        "description": "Быстро найти проект по номеру заказа, адресу, клиенту, телефону или названию и сразу получить полную карточку одним вызовом. Номер заказа — это не внутренний ID. Не вызывайте после этого crm_get для того же проекта.",
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "minLength": 1, "description": "Известное пользователю обозначение: номер заказа, адрес, клиент, телефон или название проекта."},
        }, "required": ["query"], "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "crm_finance_overview",
        "title": "Финансовое состояние компании",
        "description": "Получить рассчитанную CRM финансовую сводку и кассовый прогноз без внешнего ИИ: остаток по счетам, доходы, расходы, личные доходы и траты вне маржи, прибыль, маржинальность, будущий денежный поток и проблемные проекты.",
        "inputSchema": {"type": "object", "properties": {
            "project_query": {"type": "string", "minLength": 1, "description": "Необязательно: номер заказа, адрес, клиент, телефон или название для анализа одного проекта."},
            "date_from": {"type": "string", "format": "date", "description": "Начало периода аналитики YYYY-MM-DD."},
            "date_to": {"type": "string", "format": "date", "description": "Конец периода аналитики YYYY-MM-DD."},
            "kind": {"type": "string", "enum": ["income", "expense"], "description": "Необязательный фильтр операций аналитики."},
            "category_id": {"type": "integer", "minimum": 1},
            "account_id": {"type": "integer", "minimum": 1},
            "search": {"type": "string", "minLength": 1},
            "include_cash_forecast": {"type": "boolean", "default": True},
        }, "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "crm_calculator_catalog",
        "title": "Каталог калькулятора изделий",
        "description": "Получить доступные типы душевых, поля размеров, стекло, фурнитуру, материалы зеркал и услуги из калькулятора текущей компании. Вызывайте перед расчётом, не придумывайте идентификаторы вариантов.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "crm_calculate_product",
        "title": "Рассчитать изделие",
        "description": "Рассчитать предварительную стоимость душевой или зеркала по действующим настройкам калькулятора текущей компании. Сначала получите каталог через crm_calculator_catalog и используйте только его идентификаторы.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "product": {"type": "string", "enum": ["shower", "mirror"]},
                "configuration": {
                    "type": "object",
                    "description": "Для shower: constructionId, dimensions, glassId, hardwareId, hardwareClassId, installation и при необходимости скидка. Для mirror: width, height, materialId и options с serviceId/quantity.",
                    "additionalProperties": True,
                },
                "delivery": {
                    "type": "object",
                    "description": "Доставка: enabled, zone=inside|outside и km для выезда за город.",
                    "additionalProperties": True,
                },
            },
            "required": ["product", "configuration"],
            "additionalProperties": False,
        },
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "crm_save_calculator_quote",
        "title": "Сохранить расчёт в проект",
        "description": "Создать или обновить связанное КП калькулятора у существующего проекта и установить рассчитанную стоимость проекта. Вызывайте только после показа итога и явного подтверждения пользователя.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_query": {"type": "string", "minLength": 1, "description": "Номер заказа, адрес, клиент, телефон или название проекта."},
                "product": {"type": "string", "enum": ["shower", "mirror"]},
                "configuration": {"type": "object", "additionalProperties": True},
                "delivery": {"type": "object", "additionalProperties": True},
                "confirm": {"type": "boolean", "const": True},
            },
            "required": ["project_query", "product", "configuration", "confirm"],
            "additionalProperties": False,
        },
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "crm_list_calculator_quotes",
        "title": "Архив КП калькулятора",
        "description": "Поиск КП в архиве текущей компании по номеру, клиенту, телефону и ID. Возвращает номера, суммы, статус, связи и версию записи.",
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "maxLength": 120},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        }, "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "crm_get_calculator_quote",
        "title": "Карточка КП калькулятора",
        "description": "Получить полный состав КП по точному номеру или ID, включая параметры, цены, клиента и связь с проектом. Не путать номер КП с номером проекта.",
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 64},
        }, "required": ["query"], "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "crm_delete_calculator_quote",
        "title": "Удалить КП из архива",
        "description": "Удалить только конкретное несвязанное КП из архива текущей компании. Требует подтверждения конкретного КП, ID и версии из crm_get_calculator_quote. Не удаляет проекты или платежи. Принятые и связанные КП защищены.",
        "inputSchema": {"type": "object", "properties": {
            "quote_id": {"type": "string", "minLength": 1, "maxLength": 64},
            "expected_updated_at": {"type": "string", "minLength": 1},
            "confirm": {"type": "boolean", "const": True},
        }, "required": ["quote_id", "expected_updated_at", "confirm"], "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
    },
    {
        "name": "crm_archive_quote_catalog",
        "title": "Полный каталог штатного калькулятора",
        "description": "Получить актуальные тарифы, точные ID материалов, фурнитуры, работ и групп для админского расчёта. Только администратор.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "crm_preview_archive_quote",
        "title": "Точный расчёт многопозиционного КП",
        "description": "Считает позиции через тот же движок, что calc.cehcrm.ru. request.positions: kind mirror/shower, form с реальными ID каталога, quantity и positionName для зеркала; request.delivery и request.customer. Для изменения существующего КП передайте quote_id и expected_updated_at. Не сохраняет.",
        "inputSchema": {"type": "object", "properties": {
            "request": {"type": "object", "properties": {
                "positions": {"type": "array", "minItems": 1, "maxItems": 50, "items": {"type": "object", "properties": {
                    "kind": {"type": "string", "enum": ["mirror", "shower"]},
                    "form": {"type": "object"}, "quantity": {"type": "integer", "minimum": 1, "maximum": 999},
                    "positionName": {"type": "string", "maxLength": 200}
                }, "required": ["kind", "form"], "additionalProperties": False}},
                "delivery": {"type": "object"}, "customer": {"type": "object"}
            }, "required": ["positions"], "additionalProperties": False},
            "quote_id": {"type": "string"}, "expected_updated_at": {"type": "string"}
        }, "required": ["request"], "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "crm_save_archive_quote",
        "title": "Сохранить КП в штатный архив",
        "description": "После проверки цены сохраняет новое или редактирует допустимое КП. Передайте неизменённый request и preview_token из crm_preview_archive_quote, expected_total и confirm=true. Выдаёт фактический номер КП, повтор токена не создаёт дубликат.",
        "inputSchema": {"type": "object", "properties": {
            "request": {"type": "object"}, "preview_token": {"type": "string", "maxLength": 4096},
            "expected_total": {"type": "number", "minimum": 0}, "confirm": {"type": "boolean", "const": True}
        }, "required": ["request", "preview_token", "expected_total", "confirm"], "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "crm_get_archive_quote_pdf",
        "title": "Оригинальный PDF КП",
        "description": "Получить временную ссылку на PDF сохранённого КП, сформированный исключительно штатным PDF-шаблоном калькулятора. Передайте точный quote_id из архива. Ссылка действует 10 минут.",
        "inputSchema": {"type": "object", "properties": {"quote_id": {"type": "string", "maxLength": 64}},
            "required": ["quote_id"], "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "crm_get",
        "title": "Карточка объекта CRM",
        "description": "Получить одну карточку CRM по внутреннему идентификатору. Для проекта сначала вызовите crm_resolve_project: никогда не передавайте номер заказа в поле id.",
        "inputSchema": {"type": "object", "properties": {
            "resource": {"type": "string", "enum": _resource_enum()},
            "id": {"type": "integer", "minimum": 1, "description": "Внутренний ID объекта из результата CRM-инструмента; не номер заказа."},
        }, "required": ["resource", "id"], "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "crm_create",
        "title": "Создать объект CRM",
        "description": "Для tasks поддерживаются parent_task (внутренний ID основной задачи), scheduled_date (дата выполнения YYYY-MM-DD), due_date (крайний срок), priority=low|medium|high, city, district, address. Из речи извлекайте краткое действие; создавайте отдельные подзадачи с parent_task, а не список шагов в notes. Проект и исполнитель подзадачи должны совпадать с родителем. Передавайте полный известный адрес действия: CRM автоматически определит недостающие город и район через DaData. Для выездной задачи используйте адрес проекта, для закупки — фактический адрес магазина. Создать проект, клиента, задачу, платёж, комментарий, замер или другой разрешённый объект CRM. Для payments предпочтительно передавайте точные названия в data.category_name и data.account_name, например «Доставка» и «Безнал»: сервер сам найдёт их ID без подмены категории. Для объекта существующего проекта передайте известный пользователю номер, адрес, клиента или телефон в project_query: сервер сам найдёт внутренний project_id за один вызов. Доход или расход без проекта создавайте как payments без project и без project_query. Используйте счёт, уже названный пользователем; уточняйте только отсутствующий или неоднозначный счёт. Прямая команда с суммой, проектом и счётом является подтверждением: передайте confirm=true. possible_duplicate означает, что новая запись не создана; проверьте existing_payment_ids. Если ответ содержит operation_committed=true, операция уже сохранена: сообщите об успехе и не повторяйте вызов.",
        "inputSchema": {"type": "object", "properties": {
            "resource": {"type": "string", "enum": _resource_enum()},
            "project_query": {"type": "string", "minLength": 1, "description": "Номер заказа, адрес, клиент, телефон или название проекта. Используйте для project-comments, проектных payments, tasks, production-plans и measurement-sheets вместо предварительного поиска. Для общего дохода или расхода без проекта не передавайте."},
            "data": {"type": "object", "additionalProperties": True},
            "allow_duplicate": {"type": "boolean", "description": "Только после подтверждения пользователем отдельного нового платежа при possible_duplicate."},
            "confirm": {"type": "boolean", "description": "True только после явного подтверждения пользователя для финансовых и административных операций."},
        }, "required": ["resource", "data"], "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "crm_adjust_balance",
        "title": "Скорректировать баланс",
        "description": "Сверить фактический остаток счёта с CRM: создать отдельную положительную или отрицательную корректировку. Она изменяет текущий остаток, но не входит в доходы, расходы, прибыль и маржу. Перед вызовом явно подтвердите счёт, направление и сумму разницы с пользователем.",
        "inputSchema": {"type": "object", "properties": {
            "account_id": {"type": "integer", "minimum": 1, "description": "Внутренний ID счёта из crm_list resource=accounts."},
            "direction": {"type": "string", "enum": ["increase", "decrease"], "description": "increase, если реальный остаток выше CRM; decrease, если ниже."},
            "amount": {"type": "number", "exclusiveMinimum": 0, "description": "Абсолютная сумма расхождения в рублях."},
            "comment": {"type": "string", "minLength": 1, "maxLength": 500, "description": "Причина сверки, например «Сверка фактического остатка на 07.10.2026»."},
            "paid_at": {"type": "string", "format": "date-time", "description": "Дата и время корректировки; если не передано, используется текущее время."},
            "allow_duplicate": {"type": "boolean", "description": "Только после подтверждения пользователем отдельного нового платежа при possible_duplicate."},
            "confirm": {"type": "boolean", "const": True},
        }, "required": ["account_id", "direction", "amount", "comment", "confirm"], "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "crm_transfer_money",
        "title": "Перевести деньги между счетами",
        "description": "Перевести деньги между счетами CRM, например с безнала в наличные или обратно. Перевод изменяет остатки обоих счетов, но не считается доходом, расходом, прибылью или затратой проекта. Перед вызовом уточните оба счета, сумму и получите подтверждение.",
        "inputSchema": {"type": "object", "properties": {
            "source_account_id": {"type": "integer", "minimum": 1, "description": "Счет, с которого списываются деньги."},
            "destination_account_id": {"type": "integer", "minimum": 1, "description": "Счет, на который зачисляются деньги."},
            "amount": {"type": "number", "exclusiveMinimum": 0, "description": "Сумма перевода в рублях."},
            "comment": {"type": "string", "maxLength": 500, "description": "Необязательный комментарий к переводу."},
            "paid_at": {"type": "string", "format": "date-time", "description": "Дата и время перевода; если не передано, используется текущее время."},
            "allow_duplicate": {"type": "boolean", "description": "Только после подтверждения пользователем отдельного нового платежа при possible_duplicate."},
            "confirm": {"type": "boolean", "const": True},
        }, "required": ["source_account_id", "destination_account_id", "amount", "confirm"], "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "crm_update",
        "title": "Изменить объект CRM",
        "description": "Частично изменить существующий объект CRM. Для resource=projects можно передать номер заказа, адрес, клиента или телефон в project_query вместо внутреннего id. Перед финансовым или административным изменением подтвердить итог с пользователем.",
        "inputSchema": {"type": "object", "properties": {
            "resource": {"type": "string", "enum": _resource_enum()},
            "id": {"type": "integer", "minimum": 1, "description": "Внутренний ID объекта из результата CRM-инструмента; не номер заказа."},
            "project_query": {"type": "string", "minLength": 1, "description": "Только для resource=projects: номер заказа, адрес, клиент, телефон или название."},
            "data": {"type": "object", "additionalProperties": True},
            "confirm": {"type": "boolean", "description": "True только после явного подтверждения пользователя для финансовых и административных изменений."},
        }, "required": ["resource", "data"], "anyOf": [{"required": ["id"]}, {"required": ["project_query"]}], "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "crm_delete",
        "title": "Удалить объект CRM",
        "description": "Удалить объект CRM. Всегда требует явного подтверждения пользователя и confirm=true.",
        "inputSchema": {"type": "object", "properties": {
            "resource": {"type": "string", "enum": _resource_enum()},
            "id": {"type": "integer", "minimum": 1, "description": "Внутренний ID объекта из результата CRM-инструмента; не номер заказа."},
            "confirm": {"type": "boolean", "const": True},
        }, "required": ["resource", "id", "confirm"], "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
    },
    {
        "name": "crm_search",
        "title": "Поиск по CRM",
        "description": "Общий поиск проектов, клиентов, задач, финансов и комментариев. Для выбора проекта перед последующим действием используйте crm_resolve_project.",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string", "minLength": 1}}, "required": ["query"], "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "crm_action",
        "title": "Специальное действие CRM",
        "description": "Выполнить специальное действие: получить активность/проверки проекта, создать папку Яндекс.Диска, изменить публичную ссылку или утвердить производственный план.",
        "inputSchema": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["project_activity", "project_status_checks", "create_yandex_folder", "set_yandex_public_link", "approve_production_plan"]},
            "id": {"type": "integer", "minimum": 1, "description": "Внутренний ID проекта или производственного плана из результата CRM-инструмента; не номер заказа."},
            "data": {"type": "object", "additionalProperties": True},
            "confirm": {"type": "boolean"},
        }, "required": ["action", "id"], "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
    },
    {
        "name": "crm_upload_file",
        "title": "Загрузить файл в CRM",
        "description": "Одним вызовом найти проект и прикрепить файл из текущего чата к его полю либо опубликовать финальный PDF/DXF в папку «Чертежи» на Яндекс.Диске. Предпочитайте project_query с номером заказа или адресом; project_id нужен только если уже известен. Максимум 8 МБ.",
        "inputSchema": {"type": "object", "$defs": {"OpenAIFile": OPENAI_FILE_SCHEMA}, "properties": {
            "project_id": {"type": "integer", "minimum": 1, "description": "Внутренний ID проекта, предварительно полученный через crm_resolve_project; не номер заказа."},
            "project_query": {"type": "string", "minLength": 1, "description": "Номер заказа, адрес, клиент, телефон или название проекта; позволяет найти проект и загрузить файл за один вызов."},
            "target": {"type": "string", "enum": ["project_field", "drawings"]},
            "field_id": {"type": "integer", "minimum": 1, "description": "Идентификатор файлового поля. Для поля «Замер» можно не указывать: CRM найдёт его автоматически."},
            "file": {"$ref": "#/$defs/OpenAIFile"},
            "filename": {"type": "string", "minLength": 1},
            "content_base64": {"type": "string", "minLength": 1},
            "confirm": {"type": "boolean", "const": True},
        }, "required": ["target", "confirm"], "allOf": [
            {"anyOf": [{"required": ["project_id"]}, {"required": ["project_query"]}]},
            {"anyOf": [{"required": ["file"]}, {"required": ["filename", "content_base64"]}]},
        ], "additionalProperties": False},
        "securitySchemes": [OAUTH_SCHEME],
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
        "_meta": {"openai/fileParams": ["file"]},
    },
]

for _tool in TOOLS:
    _tool.setdefault("outputSchema", {"type": "object", "additionalProperties": True})


def _rpc_result(message_id, result):
    return JsonResponse({"jsonrpc": "2.0", "id": message_id, "result": result})


def _rpc_error(message_id, code, message, data=None, status=200):
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return JsonResponse({"jsonrpc": "2.0", "id": message_id, "error": error}, status=status)


def _tool_output(value, is_error=False):
    text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    result = {"content": [{"type": "text", "text": text}], "structuredContent": value}
    if is_error:
        result["isError"] = True
    return result


def _viewset(resource):
    from . import views
    name = RESOURCE_VIEWSETS.get(resource)
    if not name:
        raise ValueError(f"Неизвестный ресурс CRM: {resource}")
    return getattr(views, name)


def _dispatch_viewset(user, resource, operation, object_id=None, data=None, filters=None, action=None):
    factory = APIRequestFactory()
    path = f"/api/{resource}/" + (f"{object_id}/" if object_id else "")
    if operation == "list":
        req = factory.get(path, data=filters or {})
        mapping = {"get": "list"}
    elif operation == "retrieve":
        req = factory.get(path)
        mapping = {"get": "retrieve"}
    elif operation == "create":
        req = factory.post(path, data or {}, format="json")
        mapping = {"post": "create"}
    elif operation == "update":
        req = factory.patch(path, data or {}, format="json")
        mapping = {"patch": "partial_update"}
    elif operation == "delete":
        req = factory.delete(path)
        mapping = {"delete": "destroy"}
    elif operation == "action":
        req = factory.post(path, data or {}, format="json") if action not in {"activity", "status_checks"} else factory.get(path)
        mapping = {req.method.lower(): action}
    else:
        raise ValueError("Неподдерживаемая операция")
    force_authenticate(req, user=user)
    kwargs = {"pk": object_id} if object_id else {}
    response = _viewset(resource).as_view(mapping)(req, **kwargs)
    if response.status_code >= 400:
        raise McpToolError(_api_error_payload(response.status_code, response.data))
    return {"status": response.status_code, "data": getattr(response, "data", None)}


def _committed_payment_result(result):
    payment = result.get("data")
    return {
        **result,
        "operation_committed": True,
        "do_not_retry": True,
        "message": "Финансовая операция успешно сохранена в CRM. Не повторяйте создание.",
        "payment": payment,
    }


def _create_payment(user, data, allow_duplicate=False):
    """Validate access first; serialize MCP writes per account before checking repeats."""
    from .models import Account
    from .serializers import PaymentSerializer
    from .views import _visible_payments

    request = APIRequestFactory().post("/api/payments/", data, format="json")
    request.user = user
    serializer = PaymentSerializer(data=data, context={"request": request})
    if not serializer.is_valid():
        raise McpToolError(_api_error_payload(400, serializer.errors))
    values = serializer.validated_data
    account = values.get("account")
    if not account:
        raise McpToolError(_api_error_payload(400, {"account": "Укажите счёт операции."}))
    paid_date = timezone.localtime(values["paid_at"]).date()
    start = timezone.make_aware(datetime.combine(paid_date, time.min))
    end = timezone.make_aware(datetime.combine(paid_date + timedelta(days=1), time.min))
    with transaction.atomic():
        Account.objects.select_for_update().get(pk=account.pk)
        candidates = _visible_payments(user).filter(
            account=account,
            project=values.get("project"),
            category=values.get("category"),
            amount=values["amount"],
            operation_kind=values.get("operation_kind", "standard"),
            destination_account=values.get("destination_account"),
            adjustment_direction=values.get("adjustment_direction", ""),
            paid_at__gte=start, paid_at__lt=end,
        ).order_by("-id")
        if not allow_duplicate and candidates.exists():
            raise McpToolError({
                "error_type": "possible_duplicate", "status": 409,
                "message": "Похожая финансовая операция уже есть. Новая запись не создана.",
                "existing_payment_ids": list(candidates.values_list("id", flat=True)[:5]),
                "connection_active": True, "retryable": False,
                "recovery": "Покажите существующую операцию. Только если пользователь подтвердит отдельный новый платёж, повторите с allow_duplicate=true.",
            })
        return _committed_payment_result(_dispatch_viewset(user, "payments", "create", data=data))


def _normalized_directory_name(value):
    return re.sub(r"\s+", " ", str(value or "").strip().lower().replace("ё", "е"))


def _resolve_payment_directory_item(user, model, value, field_name, label):
    from .tenancy import current_workspace

    workspace = current_workspace(user)
    rows = list(model.objects.filter(workspace=workspace).order_by("id"))
    normalized = _normalized_directory_name(value)
    matches = [row for row in rows if _normalized_directory_name(row.name) == normalized]
    if len(matches) == 1:
        return matches[0]

    available = [row.name for row in rows]
    detail = {
        field_name: (
            f"{label} «{value}» не найден. "
            f"Допустимые значения: {', '.join(available) or 'справочник пуст'}."
        )
    }
    raise McpToolError(_api_error_payload(400, detail))


def _normalize_payment_references(user, data):
    from .models import Account, FinanceCategory
    from .tenancy import current_workspace

    normalized = dict(data)
    workspace = current_workspace(user)
    reference_fields = (
        ("category", "category_name", FinanceCategory, "Категория"),
        ("account", "account_name", Account, "Счёт"),
        ("destination_account", "destination_account_name", Account, "Счёт назначения"),
    )
    for id_field, name_field, model, label in reference_fields:
        name_value = normalized.pop(name_field, None)
        id_value = normalized.get(id_field)
        if name_value not in (None, ""):
            row = _resolve_payment_directory_item(user, model, name_value, name_field, label)
            if id_value not in (None, ""):
                try:
                    supplied_id = int(id_value)
                except (TypeError, ValueError):
                    supplied_id = None
                if supplied_id is not None and supplied_id != row.id:
                    raise McpToolError(_api_error_payload(400, {
                        id_field: f"{label} по ID не соответствует названию «{row.name}». Передайте только точное название.",
                    }))
            normalized[id_field] = row.id
        elif isinstance(id_value, str) and not id_value.strip().isdigit():
            normalized[id_field] = _resolve_payment_directory_item(
                user, model, id_value, id_field, label,
            ).id

    category_type = normalized.pop("category_type", None)
    category_id = normalized.get("category")
    if category_type and category_id:
        category = FinanceCategory.objects.filter(workspace=workspace, pk=category_id).first()
        if category and category.type != category_type:
            raise McpToolError(_api_error_payload(400, {
                "category_type": f"Категория «{category.name}» имеет тип {category.type}, а не {category_type}.",
            }))
    return normalized


def _call_search(user, query):
    from .views import global_search_view
    req = APIRequestFactory().get("/api/global-search/", {"q": query})
    force_authenticate(req, user=user)
    response = global_search_view(req)
    if response.status_code >= 400:
        raise ValueError({"status": response.status_code, "detail": response.data})
    return response.data


def _call_finance_overview(user, args):
    from .views import cash_forecast_view, finance_analytics_view

    parsed_dates = {}
    for field in ("date_from", "date_to"):
        if args.get(field):
            parsed_dates[field] = parse_date(args[field])
            if parsed_dates[field] is None:
                raise ValueError(f"{field} должен быть датой в формате YYYY-MM-DD")
    if parsed_dates.get("date_from") and parsed_dates.get("date_to"):
        if parsed_dates["date_from"] > parsed_dates["date_to"]:
            raise ValueError("date_from не может быть позже date_to")

    filters = {}
    if args.get("project_query"):
        filters["project"] = _resolve_project_id(user, args["project_query"])
    for source, target in (
        ("date_from", "date_from"),
        ("date_to", "date_to"),
        ("kind", "kind"),
        ("category_id", "category"),
        ("account_id", "account"),
        ("search", "search"),
    ):
        if args.get(source) not in (None, ""):
            filters[target] = args[source]

    factory = APIRequestFactory()
    analytics_request = factory.get("/api/finance-analytics/", filters)
    force_authenticate(analytics_request, user=user)
    analytics_response = finance_analytics_view(analytics_request)
    if analytics_response.status_code >= 400:
        raise ValueError({"status": analytics_response.status_code, "detail": analytics_response.data})

    result = {"analytics": analytics_response.data}
    if args.get("include_cash_forecast", True):
        cash_filters = {
            key: value
            for key, value in filters.items()
            if key in {"project", "account"}
        }
        forecast_request = factory.get("/api/cash-forecast/", cash_filters)
        force_authenticate(forecast_request, user=user)
        forecast_response = cash_forecast_view(forecast_request)
        if forecast_response.status_code >= 400:
            raise ValueError({"status": forecast_response.status_code, "detail": forecast_response.data})
        result["cash_forecast"] = forecast_response.data
        result["cash_scope"] = "Полная история выбранной компании, проекта или счёта; период аналитики не обрезает текущий остаток."
    return result


def _calculator_context(user):
    from .public_calculator import calculator_catalog_for_workspace
    from .tenancy import current_workspace

    workspace = current_workspace(user)
    settings_record, shower, mirror = calculator_catalog_for_workspace(workspace)
    return workspace, settings_record, shower, mirror


def _call_calculator_catalog(user):
    from .public_calculator import _price_version, _public_config

    _workspace, settings_record, shower, mirror = _calculator_context(user)
    return _public_config(shower, mirror, _price_version(settings_record))


def _call_calculate_product(user, args):
    from .public_calculator import calculate_product_for_workspace

    workspace, _settings_record, _shower, _mirror = _calculator_context(user)
    return calculate_product_for_workspace(
        workspace,
        args.get("product"),
        args.get("configuration"),
        args.get("delivery"),
    )


def _call_save_calculator_quote(user, args):
    from types import SimpleNamespace
    import uuid

    from django.db import transaction
    from django.utils import timezone

    from .models import CalculatorQuote, Project
    from .public_calculator import (
        _build_public_quote_payload,
        _next_quote_number,
        calculate_product_for_workspace,
    )
    from .tenancy import current_workspace

    if not args.get("confirm"):
        raise ValueError("Сохранение КП требует confirm=true после подтверждения пользователя")
    if not user.is_admin():
        raise PermissionError("Сохранять КП калькулятора может только администратор")

    workspace = current_workspace(user)
    project_id = _resolve_project_id(user, args["project_query"])
    project = Project.objects.filter(workspace=workspace, pk=project_id).first()
    if not project:
        raise ValueError("Проект не найден")

    calculation = calculate_product_for_workspace(
        workspace,
        args.get("product"),
        args.get("configuration"),
        args.get("delivery"),
    )
    settings_record, shower, mirror = _calculator_context(user)[1:]
    now = timezone.now()

    with transaction.atomic():
        quote = CalculatorQuote.objects.select_for_update().filter(project=project).first()
        quote_id = quote.quote_id if quote else f"assistant-{uuid.uuid4().hex}"
        quote_number = quote.number if quote and quote.number else _next_quote_number(workspace)
        lead = SimpleNamespace(client_name=project.client_name, client_phone=project.client_phone)
        payload = _build_public_quote_payload(
            quote_id,
            calculation,
            shower,
            mirror,
            lead,
            quote_number,
            quote.quote_created_at if quote else now,
        )
        payload["id"] = quote_id
        payload["updatedAt"] = now.isoformat()
        payload["customer"]["note"] = "Расчёт сохранён через навык CEH CRM"

        if quote:
            quote.payload = payload
            quote.updated_by = user
            quote.lead_deleted = False
            quote.project_sync_disabled = False
            quote.save(update_fields=["payload", "updated_by", "lead_deleted", "project_sync_disabled", "updated_at"])
        else:
            quote = CalculatorQuote.objects.create(
                workspace=workspace,
                quote_id=quote_id,
                project=project,
                number=quote_number,
                payload=payload,
                quote_created_at=now,
                created_by=user,
                updated_by=user,
            )

        _dispatch_viewset(user, "projects", "update", project.id, {"total_amount": calculation["amount"]})

    return {
        "project_id": project.id,
        "order_number": project.order_number,
        "quote_id": quote.quote_id,
        "quote_number": quote.number,
        "amount": calculation["amount"],
        "price_version": calculation["price_version"],
        "saved": True,
    }


def _calculator_archive_queryset(user):
    from .models import CalculatorQuote
    from .tenancy import current_workspace
    return CalculatorQuote.objects.filter(workspace=current_workspace(user), lead_deleted=False)


def _calculator_archive_summary(record):
    from .calculator_leads import quote_summary

    payload = record.payload if isinstance(record.payload, dict) else {}
    customer = payload.get("customer") or payload.get("form") or {}
    if not isinstance(customer, dict):
        customer = {}
    amount, summary = quote_summary(payload)
    return {
        "quote_id": record.quote_id,
        "number": record.number,
        "updated_at": record.updated_at.isoformat(),
        "created_at": record.quote_created_at.isoformat(),
        "project_id": record.project_id,
        "status": payload.get("status", "new"),
        "client_name": customer.get("clientName", ""),
        "client_phone": customer.get("clientPhone", ""),
        "amount": str(amount) if amount is not None else None,
        "items": summary.get("items", []),
    }


def _call_list_calculator_quotes(user, args):
    from django.db.models import Q

    records = _calculator_archive_queryset(user)
    query = str(args.get("query") or "").strip()
    if query:
        number = re.sub(r"^(?:КП\s*)?(?:№|#)?\s*", "", query, flags=re.IGNORECASE)
        records = records.filter(
            Q(number__iexact=number) | Q(quote_id__iexact=query)
            | Q(payload__customer__clientName__icontains=query)
            | Q(payload__customer__clientPhone__icontains=query)
            | Q(payload__form__clientName__icontains=query)
            | Q(payload__form__clientPhone__icontains=query)
        )
    limit = min(50, max(1, int(args.get("limit", 20))))
    rows = list(records.order_by("-quote_created_at", "-id")[:limit + 1])
    return {"quotes": [_calculator_archive_summary(row) for row in rows[:limit]], "has_more": len(rows) > limit}


def _call_get_calculator_quote(user, args):
    from django.db.models import Q

    query = str(args["query"]).strip()
    number = re.sub(r"^(?:КП\s*)?(?:№|#)?\s*", "", query, flags=re.IGNORECASE)
    records = list(_calculator_archive_queryset(user).filter(
        Q(number__iexact=number) | Q(quote_id=query)
    )[:3])
    if not records:
        raise ValueError("КП не найдено в архиве текущей компании")
    if len(records) != 1:
        return {"ambiguous": True, "quotes": [_calculator_archive_summary(record) for record in records]}
    record = records[0]
    return {**_calculator_archive_summary(record), "payload": record.payload}


def _call_delete_calculator_quote(user, args):
    from django.db import transaction

    if args.get("confirm") is not True:
        raise ValueError("Подтвердите удаление конкретного КП")
    if not user.is_admin():
        raise PermissionError("Удалять КП может только администратор")
    with transaction.atomic():
        record = _calculator_archive_queryset(user).select_for_update().filter(quote_id=args["quote_id"]).first()
        if record is None:
            raise ValueError("КП не найдено или уже удалено")
        if record.updated_at.isoformat() != args["expected_updated_at"]:
            raise ValueError("КП изменилось после проверки; перечитайте карточку и подтвердите актуальную версию")
        if record.project_id or record.quote_id.startswith("public-") or hasattr(record, "lead") or record.payload.get("status") == "accepted":
            raise ValueError("Связанное с проектом или заявкой либо принятое КП нельзя удалить этим инструментом")
        result = {"quote_id": record.quote_id, "number": record.number, "deleted": True}
        # Tombstone prevents stale offline calculator copies recreating deleted quotes.
        record.lead_deleted = True
        record.project_sync_disabled = False
        record.updated_by = user
        record.save(update_fields=["lead_deleted", "project_sync_disabled", "updated_by", "updated_at"])
        return result


def _project_candidate(project):
    return {
        "project_id": project.id,
        "order_number": project.order_number,
        "order_number_label": f"№{project.order_number:04d}" if project.order_number else "",
        "title": project.title,
        "client_name": project.client_name,
        "client_phone": project.client_phone,
        "object_address": project.object_address or "",
        "status": project.status,
    }


def _explicit_order_number(query):
    value = str(query or "").strip()
    match = re.fullmatch(
        r"(?:(?:заказ|проект)\s*)?(?:(?:номер|№|#)\s*)?0*(\d{1,6})",
        value,
        flags=re.IGNORECASE,
    )
    return int(match.group(1)) if match else None


def _call_resolve_project(user, query, include_card=True):
    from .models import Project
    from .tenancy import current_workspace

    value = str(query or "").strip()
    projects = Project.objects.filter(workspace=current_workspace(user)).select_related("client")
    if not user.is_admin():
        projects = projects.filter(manager=user)

    order_number = _explicit_order_number(value)
    if order_number is not None:
        candidates = [_project_candidate(project) for project in projects.filter(order_number=order_number)[:2]]
    else:
        search = _call_search(user, value)
        project_ids = [
            item.get("project_id") or item.get("id")
            for item in search.get("results", [])
            if item.get("type") == "project"
        ]
        by_id = {project.id: project for project in projects.filter(id__in=project_ids)}
        candidates = [_project_candidate(by_id[project_id]) for project_id in project_ids if project_id in by_id]

    if not candidates:
        status = "not_found"
        instruction = "Проект не найден. Не выполняйте запись и уточните у пользователя номер, адрес, клиента или телефон."
    elif len(candidates) == 1:
        status = "resolved"
        instruction = "Проект определён, полная карточка уже включена в project. Ответьте без дополнительного crm_get."
    else:
        status = "ambiguous"
        instruction = "Найдено несколько проектов. Покажите краткий список и попросите пользователя выбрать; до выбора ничего не изменяйте."
    result = {"query": value, "match_status": status, "projects": candidates, "instruction": instruction}
    if status == "resolved" and include_card:
        result["project"] = _dispatch_viewset(user, "projects", "retrieve", candidates[0]["project_id"])["data"]
    return result


def _resolve_project_id(user, query):
    result = _call_resolve_project(user, query, include_card=False)
    if result["match_status"] == "resolved":
        return int(result["projects"][0]["project_id"])
    if result["match_status"] == "ambiguous":
        labels = [
            " · ".join(filter(None, [project["order_number_label"], project["client_name"], project["object_address"]]))
            for project in result["projects"]
        ]
        raise ValueError({"detail": "Найдено несколько проектов", "projects": labels})
    raise ValueError("Проект не найден по номеру, адресу, клиенту, телефону или названию")


def _call_action(user, args):
    action = args["action"]
    object_id = int(args["id"])
    data = args.get("data") or {}
    if action == "project_activity":
        return _dispatch_viewset(user, "projects", "action", object_id, action="activity")
    if action == "project_status_checks":
        return _dispatch_viewset(user, "projects", "action", object_id, action="status_checks")
    if action in {"create_yandex_folder", "set_yandex_public_link", "approve_production_plan"} and not args.get("confirm"):
        raise ValueError("Это действие требует явного подтверждения пользователя: confirm=true")
    if action == "create_yandex_folder":
        return _dispatch_viewset(user, "projects", "action", object_id, data, action="yandex_disk_folder")
    if action == "set_yandex_public_link":
        return _dispatch_viewset(user, "projects", "action", object_id, data, action="yandex_disk_public_link")
    if action == "approve_production_plan":
        return _dispatch_viewset(user, "production-plans", "action", object_id, {"confirm": True}, action="approve")
    raise ValueError(f"Неизвестное действие: {action}")


def _safe_download_url(value):
    url = str(value or "").strip()
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("ChatGPT передал некорректную ссылку на файл")
    return url


def _download_chat_file(file_ref):
    url = _safe_download_url(file_ref.get("download_url"))
    try:
        response = requests.get(url, stream=True, timeout=(5, 30), allow_redirects=True)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise ValueError("Не удалось получить файл из текущего чата. Прикрепите его ещё раз.") from exc
    try:
        for hop in [*response.history, response]:
            _safe_download_url(hop.url)
    except ValueError:
        response.close()
        raise
    declared_size = response.headers.get("Content-Length")
    if declared_size:
        try:
            content_length = int(declared_size)
        except (TypeError, ValueError):
            content_length = 0
        if content_length > MAX_MCP_FILE_SIZE:
            response.close()
            raise ValueError("Файл больше 8 МБ")
    chunks = []
    total = 0
    try:
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_MCP_FILE_SIZE:
                raise ValueError("Файл больше 8 МБ")
            chunks.append(chunk)
    finally:
        response.close()
    filename = Path(str(file_ref.get("file_name") or file_ref.get("file_id") or "chat-file")).name
    content_type = str(file_ref.get("mime_type") or response.headers.get("Content-Type") or "application/octet-stream").split(";", 1)[0]
    return b"".join(chunks), filename, content_type


def _upload_content(args):
    file_ref = args.get("file")
    if isinstance(file_ref, dict):
        return _download_chat_file(file_ref)
    try:
        content = base64.b64decode(args["content_base64"], validate=True)
    except (KeyError, ValueError, TypeError) as exc:
        raise ValueError("Передайте файл из чата в поле file") from exc
    if len(content) > MAX_MCP_FILE_SIZE:
        raise ValueError("Файл больше 8 МБ")
    return content, Path(args["filename"]).name, "application/octet-stream"


def _measurement_field_id(user):
    from .models import ProjectCustomField
    from .tenancy import current_workspace

    file_fields = ProjectCustomField.objects.filter(
        workspace=current_workspace(user),
        field_type=ProjectCustomField.FieldType.FILE,
    ).order_by("sort_order", "id")
    fields = [field for field in file_fields if "замер" in field.name.casefold()]
    exact = [field for field in fields if field.name.strip().casefold() == "замер"]
    if len(exact) == 1:
        return exact[0].id
    if len(fields) == 1:
        return fields[0].id
    if not fields:
        raise ValueError("В CRM не найдено файловое поле «Замер»")
    raise ValueError("Найдено несколько файловых полей замера; укажите field_id")


def _call_upload(user, args):
    from django.core.files.uploadedfile import SimpleUploadedFile
    from .views import ProjectViewSet
    args = dict(args)
    if args.get("project_query"):
        resolved_id = _resolve_project_id(user, args["project_query"])
        if args.get("project_id") and int(args["project_id"]) != resolved_id:
            raise ValueError("project_id не соответствует project_query")
        args["project_id"] = resolved_id
    if not args.get("project_id"):
        raise ValueError("Передайте project_query или внутренний project_id")
    content, filename, content_type = _upload_content(args)
    if args["target"] == "drawings":
        if Path(filename).suffix.lower() not in {".pdf", ".dxf"}:
            raise ValueError("В папку «Чертежи» разрешены только PDF и DXF")
        from .models import Project
        from .tenancy import current_workspace
        from .yandex_disk import create_folder, ensure_project_disk_folder, get_yandex_disk_settings, join_disk_path, upload_bytes
        project = Project.objects.filter(pk=int(args["project_id"]), workspace=current_workspace(user)).first()
        if not project or (not user.is_admin() and project.manager_id != user.id):
            raise PermissionError("Проект не найден или недоступен")
        disk_settings = get_yandex_disk_settings(project.workspace)
        if not disk_settings.enabled or not disk_settings.oauth_token:
            raise ValueError("Яндекс.Диск не подключён в настройках CRM")
        if not project.yandex_disk_path:
            result = ensure_project_disk_folder(project, actor=user, force=True)
            project.refresh_from_db()
            if not result.get("ok"):
                raise ValueError(result)
        drawings_path = join_disk_path(project.yandex_disk_path, "Чертежи")
        create_folder(disk_settings.oauth_token, drawings_path)
        destination = join_disk_path(drawings_path, filename)
        upload_bytes(disk_settings.oauth_token, destination, content)
        return {"project": project.id, "filename": filename, "yandex_disk_path": destination}
    field_id = args.get("field_id") or _measurement_field_id(user)
    upload = SimpleUploadedFile(filename, content, content_type=content_type)
    request_host = next(
        (
            host
            for host in settings.ALLOWED_HOSTS
            if host not in {"*", "localhost", "127.0.0.1", "backend"} and not host.startswith(".")
        ),
        "localhost",
    )
    req = APIRequestFactory().post(
        f"/api/projects/{int(args['project_id'])}/custom-field-files/",
        {"field_id": int(field_id), "files": [upload]},
        format="multipart",
        HTTP_HOST=request_host,
        HTTP_X_FORWARDED_PROTO="https",
    )
    force_authenticate(req, user=user)
    response = ProjectViewSet.as_view({"post": "upload_custom_field_file"})(req, pk=int(args["project_id"]))
    if response.status_code >= 400:
        raise ValueError({"status": response.status_code, "detail": response.data})
    return response.data


def _execute_tool(user, token_record, name, args):
    scopes = set(token_record.scope.split())
    read_tools = {
        "crm_profile",
        "crm_list",
        "crm_resolve_project",
        "crm_finance_overview",
        "crm_calculator_catalog",
        "crm_calculate_product",
        "crm_list_calculator_quotes",
        "crm_get_calculator_quote",
        "crm_archive_quote_catalog",
        "crm_preview_archive_quote",
        "crm_get_archive_quote_pdf",
        "crm_get",
        "crm_search",
    }
    if name in read_tools and "crm.read" not in scopes:
        raise PermissionError("Токен не имеет области crm.read")
    if name not in read_tools and "crm.write" not in scopes:
        raise PermissionError("Токен не имеет области crm.write")
    if name == "crm_profile":
        display_name = user.get_full_name().strip() or user.username
        workspace_name = getattr(getattr(user, "workspace", None), "name", "CRM")
        return {
            "id": f"crm-user-{user.pk}",
            "name": display_name,
            "email": user.email or "",
            "nickname": f"{display_name} — {workspace_name}",
        }
    if name == "crm_list":
        return _dispatch_viewset(user, args["resource"], "list", filters=args.get("filters"))
    if name == "crm_resolve_project":
        return _call_resolve_project(user, args["query"])
    if name == "crm_finance_overview":
        return _call_finance_overview(user, args)
    if name == "crm_calculator_catalog":
        return _call_calculator_catalog(user)
    if name == "crm_calculate_product":
        return _call_calculate_product(user, args)
    if name == "crm_save_calculator_quote":
        return _call_save_calculator_quote(user, args)
    if name == "crm_list_calculator_quotes":
        return _call_list_calculator_quotes(user, args)
    if name == "crm_get_calculator_quote":
        return _call_get_calculator_quote(user, args)
    if name == "crm_delete_calculator_quote":
        return _call_delete_calculator_quote(user, args)
    if name in {"crm_archive_quote_catalog", "crm_preview_archive_quote", "crm_save_archive_quote", "crm_get_archive_quote_pdf"}:
        from . import archive_quote_engine
        if name == "crm_archive_quote_catalog":
            return archive_quote_engine.catalog(user)
        if name == "crm_preview_archive_quote":
            return archive_quote_engine.preview(user, args)
        if name == "crm_save_archive_quote":
            return archive_quote_engine.save(user, args)
        return archive_quote_engine.pdf_link(user, args)
    if name == "crm_get":
        return _dispatch_viewset(user, args["resource"], "retrieve", int(args["id"]))
    if name == "crm_create":
        sensitive = args["resource"] in {"payments", "accounts", "users", "project-statuses", "finance-categories"}
        if sensitive and not args.get("confirm"):
            raise ValueError("Финансовая или административная операция требует confirm=true после подтверждения пользователя")
        data = dict(args["data"])
        if args["resource"] == "payments":
            data = _normalize_payment_references(user, data)
        if args.get("project_query"):
            project_resources = {"payments", "project-comments", "production-plans", "measurement-sheets", "measurement-scans", "tasks"}
            if args["resource"] not in project_resources:
                raise ValueError("project_query поддерживается только для объектов, связанных с проектом")
            resolved_id = _resolve_project_id(user, args["project_query"])
            if data.get("project") and int(data["project"]) != resolved_id:
                raise ValueError("Поле project не соответствует project_query")
            data["project"] = resolved_id
        if args["resource"] == "payments" and not data.get("account"):
            raise ValueError(
                "Перед финансовой операцией уточните у пользователя счет и передайте его в поле account"
            )
        if args["resource"] == "payments":
            return _create_payment(user, data, args.get("allow_duplicate", False))
        return _dispatch_viewset(user, args["resource"], "create", data=data)
    if name == "crm_adjust_balance":
        if not args.get("confirm"):
            raise ValueError("Корректировка баланса требует confirm=true после подтверждения пользователя")
        data = {
            "operation_kind": "balance_adjustment",
            "adjustment_direction": args["direction"],
            "account": args["account_id"],
            "amount": args["amount"],
            "comment": args["comment"],
        }
        if args.get("paid_at"):
            data["paid_at"] = args["paid_at"]
        return _create_payment(user, data, args.get("allow_duplicate", False))
    if name == "crm_transfer_money":
        if not args.get("confirm"):
            raise ValueError("Перевод между счетами требует confirm=true после подтверждения пользователя")
        if int(args["source_account_id"]) == int(args["destination_account_id"]):
            raise ValueError("Счета списания и зачисления должны отличаться")
        data = {
            "operation_kind": "account_transfer",
            "account": args["source_account_id"],
            "destination_account": args["destination_account_id"],
            "amount": args["amount"],
            "comment": args.get("comment", ""),
        }
        if args.get("paid_at"):
            data["paid_at"] = args["paid_at"]
        return _create_payment(user, data, args.get("allow_duplicate", False))
    if name == "crm_update":
        sensitive = args["resource"] in {"payments", "accounts", "users", "project-statuses", "finance-categories"}
        if sensitive and not args.get("confirm"):
            raise ValueError("Финансовое или административное изменение требует confirm=true после подтверждения пользователя")
        object_id = args.get("id")
        if args.get("project_query"):
            if args["resource"] != "projects":
                raise ValueError("project_query при изменении поддерживается только для resource=projects")
            resolved_id = _resolve_project_id(user, args["project_query"])
            if object_id and int(object_id) != resolved_id:
                raise ValueError("id не соответствует project_query")
            object_id = resolved_id
        if not object_id:
            raise ValueError("Передайте id или project_query")
        data = dict(args["data"])
        if args["resource"] == "payments":
            data = _normalize_payment_references(user, data)
        return _dispatch_viewset(user, args["resource"], "update", int(object_id), data)
    if name == "crm_delete":
        if not args.get("confirm"):
            raise ValueError("Удаление требует confirm=true после подтверждения пользователя")
        return _dispatch_viewset(user, args["resource"], "delete", int(args["id"]))
    if name == "crm_search":
        return _call_search(user, args["query"])
    if name == "crm_action":
        return _call_action(user, args)
    if name == "crm_upload_file":
        if not args.get("confirm"):
            raise ValueError("Загрузка требует confirm=true")
        return _call_upload(user, args)
    raise ValueError(f"Неизвестный инструмент: {name}")


def _public_shower_technologist_context():
    from .models import CalculatorSettings, default_workspace

    skill_dir = SKILL_ROOT / "production-technologist"
    rule_files = [skill_dir / "SKILL.md", skill_dir / "references" / "shower-design.md", skill_dir / "references" / "av24-hardware.md"]
    rules = "\n\n".join(path.read_text(encoding="utf-8") for path in rule_files if path.is_file())
    record = CalculatorSettings.objects.filter(workspace=default_workspace()).first()
    catalog = record.shower_catalog if record and isinstance(record.shower_catalog, dict) else {}
    constructions = []
    for item in catalog.get("constructions", []):
        constructions.append({
            "id": item.get("id"),
            "title": item.get("title"),
            "shortTitle": item.get("shortTitle"),
            "sketch": item.get("sketch"),
            "fields": item.get("fields", []),
            "hardwareComponents": item.get("hardwareComponents", []),
        })
    hardware_items = []
    used_ids = {str(component.get("hardwareItemId")) for item in constructions for component in item.get("hardwareComponents", [])}
    for item in catalog.get("hardwareItems", []):
        if str(item.get("id")) not in used_ids:
            continue
        technical = item.get("technicalData") or {}
        hardware_items.append({
            "id": item.get("id"), "sku": item.get("sku"), "label": item.get("label"),
            "sourceUrl": item.get("sourceUrl"), "technicalData": {
                "drawingUrl": technical.get("drawingUrl"), "features": technical.get("features", {}),
                "sourceStatus": technical.get("sourceStatus"), "review": technical.get("review", {}),
            },
        })
    return {
        "scope": "public_shower_design_only",
        "rules": rules,
        "catalog": {"constructions": constructions, "hardwareItems": hardware_items, "finishes": catalog.get("hardware", [])},
        "safety": "Номинальные размеры поддона не являются производственными размерами стекла. Финальные PDF/DXF разрешены только после замыкания размерных цепочек и проверки точных технических карт.",
    }


def _skill_catalog():
    result = []
    if not SKILL_ROOT.exists():
        return result
    for manifest in sorted(SKILL_ROOT.glob("*/SKILL.md")):
        name = manifest.parent.name
        resources = []
        for path in sorted(p for p in manifest.parent.rglob("*") if p.is_file()):
            relative = path.relative_to(manifest.parent).as_posix()
            resources.append({
                "uri": f"skill://crm-production/{name}/{relative}",
                "digest": f"sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}",
            })
        text = manifest.read_text(encoding="utf-8")
        frontmatter = {}
        if text.startswith("---\n"):
            block = text.split("---\n", 2)[1]
            for line in block.splitlines():
                if ":" in line:
                    key, value = line.split(":", 1)
                    frontmatter[key.strip()] = value.strip()
        result.append({"uri": f"skill://crm-production/{name}/SKILL.md", "frontmatter": frontmatter, "resources": resources})
    return result


def _read_skill(uri):
    prefix = "skill://crm-production/"
    if not str(uri).startswith(prefix):
        raise ValueError("Неизвестный URI навыка")
    relative = str(uri)[len(prefix):]
    target = (SKILL_ROOT / relative).resolve()
    root = SKILL_ROOT.resolve()
    if root not in target.parents or not target.is_file():
        raise ValueError("Ресурс навыка не найден")
    return {"contents": [{"uri": uri, "mimeType": "text/markdown" if target.suffix.lower() == ".md" else "application/octet-stream", "text": target.read_text(encoding="utf-8")}]}


def _get_skill(uri):
    for skill in _skill_catalog():
        if skill["uri"] == uri:
            return {"skill": skill}
    raise ValueError("Навык не найден")


@csrf_exempt
@require_http_methods(["GET", "POST", "OPTIONS"])
def mcp_view(request):
    if request.method == "OPTIONS":
        response = JsonResponse({})
        response["Allow"] = "POST, GET, OPTIONS"
        return response
    if request.method == "GET":
        return JsonResponse({"name": "CEH CRM Production", "transport": "streamable_http", "status": "ok"})
    try:
        message = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _rpc_error(None, -32700, "Parse error")
    message_id = message.get("id")
    method = message.get("method")
    params = message.get("params") or {}
    if method == "initialize":
        return _rpc_result(message_id, {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {"listChanged": False}, "resources": {}, "extensions": {"io.modelcontextprotocol/skills": {}}},
            "serverInfo": {"name": "ceh-crm-production", "version": "1.0.0"},
            "instructions": "For fast voice replies, call crm_resolve_project once: it already returns the full project card, so do not follow it with crm_get. Use crm_finance_overview for company or project financial health; it returns deterministic CRM analytics and cash forecast without external AI. For internal commercial offers use crm_archive_quote_catalog and crm_preview_archive_quote; after user confirms the displayed total, use crm_save_archive_quote and verify crm_get_calculator_quote, then crm_get_archive_quote_pdf. The public calculator tools are preliminary only. Do not invent IDs, prices, PDF layouts, or archive records. Save a calculation to a project with crm_save_calculator_quote only after showing the total and receiving explicit confirmation. For project comments, tasks, project payments, updates, and uploads, pass the user's order number, address, client, or phone directly as project_query in the write tool; do not pre-search unless the result is ambiguous. For tasks, set priority to low, medium, or high from urgency and deadline, and pass the complete known action address; CRM fills missing city and district through DaData. Use the project address only for work at the client site, never for a procurement trip. Create general income or expenses not tied to an order as payments without project and without project_query. Before financial writes, resolve the account from the user’s explicit instruction and current account directory. Ask only if the account is missing or ambiguous. A direct instruction specifying the action and its parameters is confirmation; pass confirm=true without asking again. Never infer cash versus cashless. On possible_duplicate, inspect existing_payment_ids and do not write again unless the user confirms a distinct new payment with allow_duplicate=true. Never call a parameter error a denial of access. If the host blocks a tool before a CRM response, identify that as a host approval rejection, not a CRM error; do not bypass it. For payments, pass exact human-readable names in data.category_name and data.account_name; never substitute a similar category after an error. For transfers, explicitly ask for both source and destination accounts and use crm_transfer_money; transfers change account balances but never income, expense, profit, margin, or project costs. The categories 'Личные доходы' and 'Личные траты' must have affects_margin=false: they change the selected account and cash forecast but never business profit or margin. Use crm_adjust_balance only for a confirmed reconciliation difference: it changes cash balance but never monthly income, expenses, profit, or margin. A financial response with operation_committed=true is definitive confirmation that the operation is already saved: report success, include its ID, and never retry it or describe it as rejected. Tool errors do not revoke CRM access. For retryable invalid_input or not_found errors, inspect details, refresh the relevant CRM directory, correct the parameters, and retry the original action. If a payment category is invalid, use only an exact category from details or finance-categories and retry; never replace it with another category. Only invalid_token requires reconnecting. Never treat an order number as an internal ID. Confirm destructive, financial, approval, and administrative changes.",
        })
    if method in {"notifications/initialized", "ping"}:
        return _rpc_result(message_id, {})
    if method == "tools/list":
        return _rpc_result(message_id, {"tools": TOOLS})
    if method == "skills/list":
        return _rpc_result(message_id, {"skills": _skill_catalog()})
    if method in {"skills/get", "resources/read"}:
        try:
            payload = _get_skill(params.get("uri")) if method == "skills/get" else _read_skill(params.get("uri"))
            return _rpc_result(message_id, payload)
        except ValueError as exc:
            return _rpc_error(message_id, -32602, str(exc))
    if method != "tools/call":
        return _rpc_error(message_id, -32601, f"Метод не поддерживается: {method}")
    tool_name = params.get("name")
    if tool_name == PUBLIC_TECHNOLOGIST_TOOL:
        return _rpc_result(message_id, _tool_output(_public_shower_technologist_context()))
    token_record = authenticate_mcp_request(request)
    if not token_record:
        metadata_url = request.build_absolute_uri("/.well-known/oauth-protected-resource")
        challenge = (
            f'Bearer resource_metadata="{metadata_url}", error="invalid_token", '
            'error_description="Sign in to CRM to continue"'
        )
        result = _rpc_result(message_id, {
            "content": [{"type": "text", "text": "Требуется вход в CRM"}],
            "isError": True,
            "_meta": {"mcp/www_authenticate": [challenge]},
        })
        result.status_code = 401
        result["WWW-Authenticate"] = challenge
        return result
    try:
        value = _execute_tool(token_record.user, token_record, tool_name, dict(params.get("arguments") or {}))
        return _rpc_result(message_id, _tool_output(value))
    except McpToolError as exc:
        return _rpc_result(message_id, _tool_output(exc.payload, is_error=True))
    except PermissionError as exc:
        return _rpc_result(message_id, _tool_output({
            "error_type": "scope_denied",
            "message": str(exc),
            "retryable": False,
            "connection_active": True,
        }, is_error=True))
    except Exception as exc:
        return _rpc_result(message_id, _tool_output({
            "error_type": "operation_error",
            "message": str(exc),
            "retryable": True,
            "connection_active": True,
            "recovery": "Проверьте параметры по справочникам CRM и повторите исходную операцию после исправления.",
        }, is_error=True))
