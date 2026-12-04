"""Единое правило видимости can_view(user, obj) для list/item/note.

Правила:
- создатель всегда видит своё;
- исполнитель задачи (assigned_to) всегда её видит;
- private  -> только создатель (+ исполнитель, если назначен);
- everyone -> все пользователи;
- selected -> создатель + shared_with (+ исполнитель задачи).

Пункты покупок наследуют видимость списка: если в obj (строка items c JOIN)
list_type == 'shopping', правило применяется к полям списка. Видимость списка
НЕ ограничивает видимость задачи внутри списка задач — это независимые ACL.

ВСЕ выборки и вычисление получателей пушей идут через эту функцию.
"""
import json


def _shared_ids(obj: dict) -> list[int]:
    try:
        return [int(x) for x in json.loads(obj.get("shared_with") or "[]")]
    except (ValueError, TypeError):
        return []


def can_view(user: dict, obj: dict | None) -> bool:
    if obj is None:
        return False
    if obj.get("list_type") == "shopping":
        # пункт покупок -> ACL родительского списка
        obj = {
            "created_by": obj.get("list_created_by"),
            "visibility": obj.get("list_visibility"),
            "shared_with": obj.get("list_shared_with"),
        }
    uid = user["id"]
    if obj.get("created_by") == uid:
        return True
    if obj.get("assigned_to") is not None and obj.get("assigned_to") == uid:
        return True
    visibility = obj.get("visibility") or "private"
    if visibility == "everyone":
        return True
    if visibility == "selected":
        return uid in _shared_ids(obj)
    return False  # private


def viewers(obj: dict, users: list[dict]) -> list[dict]:
    """Все пользователи, которым виден объект (получатели пушей и т.п.)."""
    return [u for u in users if can_view(u, obj)]
