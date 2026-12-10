"""Single-shot read-through tools — fitness age, HRV night detail, activity
workouts. These bypass the SQLite cache because the upstream endpoints are
cheap and the data isn't bulk-queried."""
from __future__ import annotations

from ..providers.registry import get_garmin_provider
from ._shared import error_payload, parse_date


async def fitness_age(day: str) -> dict:
    try:
        d = parse_date(day)
        provider, _ = await get_garmin_provider()
        point = await provider.fetch_fitness_age(d)
        if point is None:
            return {"day": d.isoformat(), "fitness_age": None, "raw": {}}
        return {
            "day": d.isoformat(),
            "fitness_age": point.value,
            "raw": point.raw,
        }
    except Exception as err:  # noqa: BLE001
        return error_payload(err)


async def hrv_night_detail(day: str) -> dict:
    try:
        d = parse_date(day)
        provider, _ = await get_garmin_provider()
        raw = await provider.fetch_hrv_night(d)
        return {"day": d.isoformat(), "detail": raw}
    except Exception as err:  # noqa: BLE001
        return error_payload(err)


async def activity_workouts(activity_id: str) -> dict:
    try:
        provider, _ = await get_garmin_provider()
        raw = await provider.fetch_activity_workouts(activity_id)
        return {"activity_id": activity_id, "workouts": raw}
    except Exception as err:  # noqa: BLE001
        return error_payload(err)


# ---- expanded Garmin passthroughs -----------------------------------------

async def activity_fit(activity_id: str) -> dict:
    """Return the raw .FIT file for an activity, base64-encoded."""
    try:
        import base64
        provider, _ = await get_garmin_provider()
        blob = await provider.fetch_activity_fit(activity_id)
        return {
            "activity_id": activity_id,
            "fit_base64": base64.b64encode(blob).decode("ascii") if blob else "",
            "bytes": len(blob) if blob else 0,
        }
    except Exception as err:  # noqa: BLE001
        return error_payload(err)


async def activity_types() -> dict:
    try:
        provider, _ = await get_garmin_provider()
        return {"types": await provider.fetch_activity_types()}
    except Exception as err:  # noqa: BLE001
        return error_payload(err)


async def food_log(day: str) -> dict:
    try:
        d = parse_date(day)
        provider, _ = await get_garmin_provider()
        return {"day": d.isoformat(), "food_log": await provider.fetch_food_log(d)}
    except Exception as err:  # noqa: BLE001
        return error_payload(err)


async def hr_detail(day: str) -> dict:
    try:
        d = parse_date(day)
        provider, _ = await get_garmin_provider()
        return {"day": d.isoformat(), "heart_rate": await provider.fetch_hr_detail(d)}
    except Exception as err:  # noqa: BLE001
        return error_payload(err)


async def sleep_night_detail(day: str) -> dict:
    try:
        d = parse_date(day)
        provider, _ = await get_garmin_provider()
        return {"day": d.isoformat(), "sleep": await provider.fetch_sleep_night_detail(d)}
    except Exception as err:  # noqa: BLE001
        return error_payload(err)


async def spo2(day: str) -> dict:
    try:
        d = parse_date(day)
        provider, _ = await get_garmin_provider()
        return {"day": d.isoformat(), "spo2": await provider.fetch_spo2(d)}
    except Exception as err:  # noqa: BLE001
        return error_payload(err)


async def steps_series(start: str, end: str) -> dict:
    try:
        from ..config import get_settings
        from ._shared import clamp_range
        s, e = parse_date(start), parse_date(end)
        s, e, clamped = clamp_range(s, e, get_settings().max_range_days)
        provider, _ = await get_garmin_provider()
        rows = await provider.fetch_steps_series(s, e)
        return {
            "range": {"start": s.isoformat(), "end": e.isoformat(), "clamped": clamped},
            "steps": rows,
        }
    except Exception as err:  # noqa: BLE001
        return error_payload(err)


async def weight_goals(start: str, end: str) -> dict:
    try:
        from ..config import get_settings
        from ._shared import clamp_range
        s, e = parse_date(start), parse_date(end)
        s, e, clamped = clamp_range(s, e, get_settings().max_range_days)
        provider, _ = await get_garmin_provider()
        rows = await provider.fetch_weight_goals(s, e)
        return {
            "range": {"start": s.isoformat(), "end": e.isoformat(), "clamped": clamped},
            "goals": rows,
        }
    except Exception as err:  # noqa: BLE001
        return error_payload(err)


async def hr_zones() -> dict:
    try:
        provider, _ = await get_garmin_provider()
        return {"zones": await provider.fetch_hr_zones()}
    except Exception as err:  # noqa: BLE001
        return error_payload(err)


async def menstrual_cycle_day(day: str) -> dict:
    try:
        from datetime import date as _date
        d = parse_date(day)
        provider, _ = await get_garmin_provider()
        raw = await provider.fetch_menstrual_cycle_day(d, _date.today())
        return {"day": d.isoformat(), "detail": raw}
    except Exception as err:  # noqa: BLE001
        return error_payload(err)


async def menstrual_cycle_summary(day: str) -> dict:
    try:
        d = parse_date(day)
        provider, _ = await get_garmin_provider()
        raw = await provider.fetch_menstrual_cycle_summary(d)
        return {"day": d.isoformat(), "summary": raw}
    except Exception as err:  # noqa: BLE001
        return error_payload(err)


async def user_profile() -> dict:
    try:
        provider, _ = await get_garmin_provider()
        return {"profile": await provider.fetch_user_profile()}
    except Exception as err:  # noqa: BLE001
        return error_payload(err)


async def wellness_activities(start: str, end: str) -> dict:
    try:
        from ..config import get_settings
        from ._shared import clamp_range
        s, e = parse_date(start), parse_date(end)
        s, e, clamped = clamp_range(s, e, get_settings().max_range_days)
        provider, _ = await get_garmin_provider()
        rows = await provider.fetch_wellness_activities(s, e)
        return {
            "range": {"start": s.isoformat(), "end": e.isoformat(), "clamped": clamped},
            "activities": rows,
        }
    except Exception as err:  # noqa: BLE001
        return error_payload(err)
