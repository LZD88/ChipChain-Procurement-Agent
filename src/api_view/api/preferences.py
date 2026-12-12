"""Authenticated account preference management used by the settings page."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel

from agent.mysql_storage import mysql_storage
from agent.user_preferences import CHART_TYPES, OUTPUT_FORMATS, UserPreferencesRepository
from api_view.auth import require_same_origin_request, require_user


router = APIRouter(prefix="/preferences", dependencies=[Depends(require_same_origin_request)])
DEFAULTS = {
    "preferred_output": "table",
    "preferred_currency": "CNY",
    "preferred_language": "zh-CN",
    "preferred_chart_type": None,
}


class PreferencePatch(BaseModel):
    preferred_output: Literal["table", "chart", "text", "bullets"] | None = None
    preferred_chart_type: str | None = None
    preferred_currency: str | None = None
    preferred_language: str | None = None


def _response(preferences: dict[str, str]) -> dict[str, object]:
    return {
        "preferences": preferences,
        "effective": {**DEFAULTS, **preferences},
        "defaults": DEFAULTS,
        "options": {
            "outputFormats": sorted(OUTPUT_FORMATS),
            "chartTypes": sorted(CHART_TYPES),
            "currencies": ["CNY", "USD", "EUR", "JPY"],
            "languages": ["zh-CN", "en-US", "ja-JP"],
        },
    }


@router.get("")
async def get_preferences(response: Response, user_id: str = Depends(require_user)):
    response.headers["Cache-Control"] = "no-store"
    return _response(await UserPreferencesRepository(mysql_storage, user_id).get())


@router.patch("")
async def update_preferences(body: PreferencePatch, response: Response, user_id: str = Depends(require_user)):
    changes = {name: getattr(body, name) for name in body.model_fields_set}
    try:
        preferences = await UserPreferencesRepository(mysql_storage, user_id).update(changes)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    response.headers["Cache-Control"] = "no-store"
    return _response(preferences)


@router.delete("")
async def reset_preferences(response: Response, user_id: str = Depends(require_user)):
    await UserPreferencesRepository(mysql_storage, user_id).clear()
    response.headers["Cache-Control"] = "no-store"
    return _response({})
