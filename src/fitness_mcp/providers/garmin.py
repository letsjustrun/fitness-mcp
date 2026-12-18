"""Garmin Connect Personal API adapter.

Built on Garmin's official client `garmin-connect-personal-api-python`
(package `garmin_personal_api`), so we do not maintain endpoint strings or
response shapes ourselves — the client owns both.

Our job here:
1. Hold the user's Personal API key and hand it to `PersonalApiAuthenticator`
   (which exchanges it for a 24-hour bearer and caches it on disk).
2. Wrap the client's sync methods in `asyncio.to_thread` so they fit our
   async `Provider` interface.
3. Thread a custom CA bundle through the shared `requests.Session` so we work
   on networks with TLS inspection (Zscaler, Netskope, …).
4. Normalize the official client's JSON into our unified models.

The authenticator caches the bearer in
`~/.config/garmin/connect-personal-api-bearer-token.json`. A 401 on any data
endpoint re-obtains the token once and retries.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime
from typing import Any, Sequence

import requests
from garmin_personal_api import (
    GarminPersonalApiClient,
    GarminPersonalApiError,
    HttpError,
    PersonalApiAuthenticator,
)

from ..errors import ProviderAuthError, ProviderFetchError
from ..models import (
    Activity,
    BodyBatteryDay,
    DailyWellness,
    HydrationDay,
    MetricPoint,
    SleepNight,
    StressDay,
    WeightMeasurement,
)
from .base import Provider

log = logging.getLogger(__name__)


class GarminProvider(Provider):
    name = "garmin"

    def __init__(
        self,
        api_key: str,
        http_timeout: float = 30.0,
        ca_bundle: str | None = None,
        token_cache_file: str | None = None,
    ) -> None:
        if not api_key:
            raise ProviderAuthError(
                "Garmin Personal API key is empty. In HTTP mode, Claude must "
                "send 'Authorization: Bearer <your-garmin-key>'. In stdio mode, "
                "set GARMIN_PERSONAL_API_KEY in .env."
            )
        self._api_key = api_key
        self._timeout = http_timeout
        self._session = requests.Session()
        # Browser-shaped User-Agent. Default `python-requests/x.y.z` has
        # been observed to get 500 from Garmin's token endpoint when the
        # request originates from a cloud datacenter IP; the same IP with
        # a browser-shaped UA (or curl) passes through fine. Low-risk
        # change to mimic a normal HTTP client.
        self._session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                "Version/17.0 Safari/605.1.15"
            ),
            "Accept": "*/*",
        })
        if ca_bundle:
            self._session.verify = ca_bundle

        # Diagnostic: log the response status + headers of every Garmin call
        # so we can see which intermediary (Cloudflare, Garmin WAF, nginx) is
        # returning 500. Mounted as a response hook on the session.
        def _log_response(resp, *args, **kwargs):
            if "connectapi.garmin.com" in resp.url:
                hdr_snapshot = {
                    k: resp.headers.get(k) for k in (
                        "server", "x-amzn-requestid", "x-amz-cf-id",
                        "cf-ray", "cf-cache-status",
                        "x-garmin-request-id", "x-request-id",
                        "via", "x-cache", "content-length", "content-type",
                        "x-ratelimit-remaining", "retry-after",
                    ) if resp.headers.get(k)
                }
                log.info("garmin resp %s %s headers=%s body=%r",
                         resp.status_code, resp.url, hdr_snapshot,
                         (resp.text or "")[:400])
            return resp
        self._session.hooks["response"].append(_log_response)
        auth_kwargs: dict[str, object] = {
            "timeout": http_timeout,
            "session": self._session,
        }
        if token_cache_file is not None:
            auth_kwargs["bearer_token_cache_file"] = token_cache_file
        self._authenticator = PersonalApiAuthenticator(**auth_kwargs)
        self._client: GarminPersonalApiClient | None = None
        self._lock = asyncio.Lock()

    async def close(self) -> None:
        def _shutdown() -> None:
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:  # noqa: BLE001
                    pass
            try:
                self._authenticator.close()
            except Exception:  # noqa: BLE001
                pass
            self._session.close()

        await asyncio.to_thread(_shutdown)

    # ------------------------------------------------------------------ auth

    async def _obtain_client(self, force_refresh: bool = False) -> GarminPersonalApiClient:
        async with self._lock:
            if self._client is not None and not force_refresh:
                return self._client
            log.info(
                "%s: %s Garmin bearer token",
                self.name,
                "refreshing" if self._client is not None else "obtaining",
            )
            try:
                bearer = await asyncio.to_thread(
                    self._authenticator.obtain_token,
                    self._api_key,
                    force_refresh=force_refresh,
                )
            except HttpError as e:
                raise self._translate_auth(e) from e
            except GarminPersonalApiError as e:
                raise ProviderAuthError(str(e)) from e
            if self._client is None:
                self._client = GarminPersonalApiClient(
                    bearer_token=bearer.access_token,
                    timeout=self._timeout,
                    session=self._session,
                )
            else:
                self._client.update_bearer_token(bearer.access_token)
            return self._client

    async def _call(self, fn_name: str, /, *args, **kwargs) -> Any:
        """Call a method on the official client, refreshing on 401 once."""
        client = await self._obtain_client()
        try:
            return await asyncio.to_thread(getattr(client, fn_name), *args, **kwargs)
        except HttpError as e:
            if _is_401(e):
                log.info("Garmin returned 401; refreshing bearer and retrying once")
                client = await self._obtain_client(force_refresh=True)
                try:
                    return await asyncio.to_thread(getattr(client, fn_name), *args, **kwargs)
                except HttpError as inner:
                    raise self._translate_fetch(fn_name, inner) from inner
            raise self._translate_fetch(fn_name, e) from e
        except GarminPersonalApiError as e:
            raise ProviderFetchError(f"Garmin {fn_name}: {e}") from e

    # ----------------------------------------------------------------- fetch

    # Garmin's range endpoints cap the window at 30 days. Longer ranges
    # return a 400 'invalid range' from upstream — we chunk client-side.
    _MAX_RANGE_DAYS = 30

    async def _call_chunked(self, fn_name: str, start: date, end: date) -> list:
        """Call `fn_name(start_date, end_date)` across 30-day windows and
        concatenate the results. Preserves Garmin's native response order
        within each chunk; use for any endpoint with the 30-day cap.
        """
        rows: list = []
        from datetime import timedelta
        cursor = start
        while cursor <= end:
            window_end = min(cursor + timedelta(days=self._MAX_RANGE_DAYS - 1), end)
            chunk = await self._call(fn_name, cursor, window_end)
            rows.extend(_as_list(chunk))
            cursor = window_end + timedelta(days=1)
        return rows

    async def fetch_activities(self, start: date, end: date) -> Sequence[Activity]:
        raw = await self._call(
            "search_activities",
            start_date=start,
            end_date=end,
            start=0,
            limit=100,
        )
        return [self._to_activity(item) for item in _as_list(raw)]

    async def fetch_activity_detail(self, activity_id: str) -> dict:
        return await self._call("get_activity", activity_id)

    async def fetch_sleep(self, start: date, end: date) -> Sequence[SleepNight]:
        # 30-day cap on the upstream endpoint — chunk long ranges.
        raw = await self._call_chunked("get_daily_sleep_summaries", start, end)
        return [self._to_sleep(item) for item in raw]

    async def fetch_daily_wellness(self, start: date, end: date) -> Sequence[DailyWellness]:
        raw = await self._call_chunked("get_daily_summaries", start, end)
        return [self._to_wellness(item) for item in raw]

    async def fetch_metrics(self, start: date, end: date) -> Sequence[MetricPoint]:
        """VO2max + HRV per day. Each sub-fetch is defensive — if the user
        has never recorded that metric, we log and continue.
        """
        points: list[MetricPoint] = []
        try:
            for item in await self._call_chunked("get_daily_vo2_max", start, end):
                pt = self._to_vo2max(item)
                if pt is not None:
                    points.append(pt)
        except ProviderFetchError as e:
            log.warning("skipping vo2max: %s", e)

        try:
            for item in await self._call_chunked("get_daily_hrv_summaries", start, end):
                pt = self._to_hrv(item)
                if pt is not None:
                    points.append(pt)
        except ProviderFetchError as e:
            log.warning("skipping hrv: %s", e)

        return points

    # ------------------------ additional daily series ----------------------

    async def fetch_body_battery(self, start: date, end: date) -> Sequence[BodyBatteryDay]:
        raw = await self._call_chunked("get_daily_body_battery", start, end)
        return [self._to_body_battery(item) for item in raw if item]

    async def fetch_stress(self, start: date, end: date) -> Sequence[StressDay]:
        raw = await self._call_chunked("get_daily_stress", start, end)
        return [self._to_stress(item) for item in raw if item]

    async def fetch_weight(self, start: date, end: date) -> Sequence[WeightMeasurement]:
        raw = await self._call_chunked("get_weight_measurements", start, end)
        out: list[WeightMeasurement] = []
        for item in raw:
            w = self._to_weight(item)
            if w is not None:
                out.append(w)
        return out

    async def fetch_hydration(self, start: date, end: date) -> Sequence[HydrationDay]:
        raw = await self._call_chunked("get_daily_hydration", start, end)
        return [self._to_hydration(item) for item in raw if item]

    async def fetch_hrv_night(self, day: date) -> dict:
        return await self._call("get_daily_hrv", day) or {}

    async def fetch_activity_workouts(self, activity_id: str) -> dict:
        return await self._call("get_activity_workouts", activity_id) or {}

    # ---- raw passthrough endpoints (no caching) -----------------------------

    async def fetch_activity_fit(self, activity_id: str) -> bytes:
        return await self._call("download_activity", activity_id) or b""

    async def fetch_activity_types(self) -> list[dict]:
        raw = await self._call("get_activity_types")
        return _as_list(raw)

    async def fetch_food_log(self, day: date) -> dict:
        return await self._call("get_daily_food_logs", day) or {}

    async def fetch_hr_detail(self, day: date) -> dict:
        return await self._call("get_daily_heart_rate", day) or {}

    async def fetch_sleep_night_detail(self, day: date) -> dict:
        return await self._call("get_daily_sleep", day) or {}

    async def fetch_spo2(self, day: date) -> dict:
        return await self._call("get_daily_spo2", day) or {}

    async def fetch_steps_series(self, start: date, end: date) -> list[dict]:
        # 30-day cap on this endpoint too.
        return await self._call_chunked("get_daily_steps", start, end)

    async def fetch_weight_goals(self, start: date, end: date) -> list[dict]:
        return await self._call_chunked("get_effective_weight_goals", start, end)

    async def fetch_hr_zones(self) -> dict:
        return await self._call("get_heart_rate_zones") or {}

    async def fetch_menstrual_cycle_day(self, day: date, today: date) -> dict:
        return await self._call("get_menstrual_cycle_day_view", day, today) or {}

    async def fetch_menstrual_cycle_summary(self, day: date) -> dict:
        return await self._call("get_menstrual_cycle_summary", day) or {}

    async def fetch_user_profile(self) -> dict:
        return await self._call("get_user_profile_settings") or {}

    async def fetch_wellness_activities(self, start: date, end: date) -> list[dict]:
        return await self._call_chunked("get_wellness_activity_summaries", start, end)

    async def fetch_fitness_age(self, day: date) -> MetricPoint | None:
        raw = await self._call("get_fitness_age", day)
        if not isinstance(raw, dict):
            return None
        value = (
            raw.get("chronologicalAge")  # some responses expose age-related fields
            or raw.get("fitnessAge")
            or raw.get("value")
        )
        return MetricPoint(
            source=self.name,
            day=day,
            metric="fitness_age",
            value=_as_float(value),
            raw=raw,
        )

    # -------------------------------------------------------------- normalize

    def _to_activity(self, item: dict) -> Activity:
        start_s = item.get("startTimeLocal") or item.get("startTimeGMT")
        start_dt = _parse_dt(start_s)
        sport_val = item.get("activityType")
        if isinstance(sport_val, dict):
            sport = sport_val.get("typeKey")
        else:
            sport = sport_val or item.get("sport")
        return Activity(
            source=self.name,
            id=str(item.get("activityId") or item.get("id") or ""),
            day=(start_dt.date() if start_dt else _today()),
            sport=sport,
            name=item.get("activityName") or item.get("name"),
            start=start_dt,
            km=_meters_to_km(item.get("distance")),
            minutes=_seconds_to_minutes(item.get("duration")),
            avg_hr=_as_int(item.get("averageHR")),
            max_hr=_as_int(item.get("maxHR")),
            elevation_m=_as_float(item.get("elevationGain")),
            training_load=_as_float(item.get("activityTrainingLoad")),
            # Running form metrics — present on running/trail-running activities;
            # Garmin returns null for sports where they're not measured.
            avg_cadence=_as_int(item.get("averageRunningCadenceInStepsPerMinute")),
            max_cadence=_as_int(item.get("maxRunningCadenceInStepsPerMinute")),
            avg_ground_contact_ms=_as_int(item.get("avgGroundContactTime")),
            avg_vertical_oscillation_cm=_as_float(item.get("avgVerticalOscillation")),
            avg_vertical_ratio=_as_float(item.get("avgVerticalRatio")),
            avg_stride_length_cm=_as_float(item.get("avgStrideLength")),
            # HR zone time (seconds)
            hr_z1_sec=_as_int(item.get("hrTimeInZone_1")),
            hr_z2_sec=_as_int(item.get("hrTimeInZone_2")),
            hr_z3_sec=_as_int(item.get("hrTimeInZone_3")),
            hr_z4_sec=_as_int(item.get("hrTimeInZone_4")),
            hr_z5_sec=_as_int(item.get("hrTimeInZone_5")),
            # Training effect
            aerobic_te=_as_float(item.get("aerobicTrainingEffect")),
            anaerobic_te=_as_float(item.get("anaerobicTrainingEffect")),
            training_effect_label=item.get("trainingEffectLabel"),
            # Fastest splits
            fastest_1k_sec=_as_float(item.get("fastestSplit_1000")),
            fastest_mile_sec=_as_float(item.get("fastestSplit_1609")),
            # Power + laps
            avg_power=_as_int(item.get("avgPower")),
            max_power=_as_int(item.get("maxPower")),
            lap_count=_as_int(item.get("lapCount")),
            raw=item,
        )

    def _to_sleep(self, item: dict) -> SleepNight:
        # Garmin's Personal API: overall sleep score lives at
        # sleepScores.overall.value; older keys kept as fallbacks.
        score = (
            _dig(item, "sleepScores", "overall", "value")
            or (item.get("sleepScore") if not isinstance(item.get("sleepScore"), dict)
                else item.get("sleepScore", {}).get("value"))
        )
        return SleepNight(
            source=self.name,
            day=_parse_date(item.get("calendarDate")) or _today(),
            hours=_seconds_to_hours(item.get("sleepTimeSeconds")),
            deep_min=_seconds_to_min(item.get("deepSleepSeconds")),
            rem_min=_seconds_to_min(item.get("remSleepSeconds")),
            light_min=_seconds_to_min(item.get("lightSleepSeconds")),
            awake_min=_seconds_to_min(item.get("awakeSleepSeconds")),
            score=_as_int(score),
            raw=item,
        )

    def _to_wellness(self, item: dict) -> DailyWellness:
        # Garmin's Personal API returns wellness as a nested document.
        return DailyWellness(
            source=self.name,
            day=_parse_date(item.get("calendarDate")) or _today(),
            steps=_as_int(_dig(item, "movement", "steps", "value")),
            resting_hr=_as_int(_dig(item, "heartRate", "restingValue")),
            stress_avg=_as_int(_dig(item, "stress", "avgLevel")),
            body_battery_high=_as_int(_dig(item, "bodyBattery", "maxValue")),
            body_battery_low=_as_int(_dig(item, "bodyBattery", "minValue")),
            raw=item,
        )

    def _to_vo2max(self, item: dict) -> MetricPoint | None:
        # Shape: {"generic": {calendarDate, vo2MaxPreciseValue, vo2MaxValue, ...}, "cycling": null|{...}}
        # Prefer the running/generic reading; fall back to cycling if that's all we have.
        for key in ("generic", "cycling"):
            sub = item.get(key)
            if isinstance(sub, dict) and sub.get("calendarDate") is not None:
                return MetricPoint(
                    source=self.name,
                    day=_parse_date(sub.get("calendarDate")) or _today(),
                    metric="vo2max",
                    value=_as_float(sub.get("vo2MaxPreciseValue") or sub.get("vo2MaxValue")),
                    raw=item,
                )
        return None

    def _to_body_battery(self, item: dict) -> BodyBatteryDay:
        # Reuse the same field names we've already seen on daily wellness.
        return BodyBatteryDay(
            source=self.name,
            day=_parse_date(item.get("calendarDate")) or _today(),
            min_value=_as_int(item.get("minValue") or _dig(item, "bodyBattery", "minValue")),
            max_value=_as_int(item.get("maxValue") or _dig(item, "bodyBattery", "maxValue")),
            charged=_as_int(item.get("chargedValue") or _dig(item, "bodyBattery", "chargedValue")),
            drained=_as_int(item.get("drainedValue") or _dig(item, "bodyBattery", "drainedValue")),
            latest=_as_int(item.get("latestValue") or _dig(item, "bodyBattery", "latestValue")),
            raw=item,
        )

    def _to_stress(self, item: dict) -> StressDay:
        return StressDay(
            source=self.name,
            day=_parse_date(item.get("calendarDate")) or _today(),
            avg_level=_as_int(item.get("avgStressLevel") or _dig(item, "stress", "avgLevel")),
            max_level=_as_int(item.get("maxStressLevel") or _dig(item, "stress", "maxLevel")),
            rest_sec=_ms_to_sec(item.get("restStressDurationInMillis")
                                or _dig(item, "stress", "restDurationInMillis")),
            activity_sec=_ms_to_sec(item.get("activityStressDurationInMillis")
                                    or _dig(item, "stress", "activityDurationInMillis")),
            low_sec=_ms_to_sec(item.get("lowStressDurationInMillis")
                               or _dig(item, "stress", "lowStressDurationInMillis")),
            medium_sec=_ms_to_sec(item.get("mediumStressDurationInMillis")
                                  or _dig(item, "stress", "mediumStressDurationInMillis")),
            high_sec=_ms_to_sec(item.get("highStressDurationInMillis")
                                or _dig(item, "stress", "highStressDurationInMillis")),
            raw=item,
        )

    def _to_weight(self, item: dict) -> WeightMeasurement | None:
        # Weight entries come stamped with a timestamp, not a calendar date.
        ts = item.get("date") or item.get("timestampGMT") or item.get("samplePk")
        taken = _parse_dt(ts) if isinstance(ts, str) else None
        if taken is None and isinstance(ts, (int, float)):
            # Milliseconds epoch
            from datetime import UTC
            taken = datetime.fromtimestamp(float(ts) / 1000.0, tz=UTC)
        if taken is None:
            return None
        grams = item.get("weight")
        kg = round(float(grams) / 1000.0, 2) if isinstance(grams, (int, float)) else None
        return WeightMeasurement(
            source=self.name,
            day=taken.date(),
            taken_at=taken,
            weight_kg=kg,
            bmi=_as_float(item.get("bmi")),
            body_fat_pct=_as_float(item.get("bodyFat")),
            muscle_mass_kg=round(float(item["muscleMass"]) / 1000.0, 2)
                            if isinstance(item.get("muscleMass"), (int, float)) else None,
            bone_mass_kg=round(float(item["boneMass"]) / 1000.0, 2)
                          if isinstance(item.get("boneMass"), (int, float)) else None,
            body_water_pct=_as_float(item.get("bodyWater")),
            raw=item,
        )

    def _to_hydration(self, item: dict) -> HydrationDay:
        return HydrationDay(
            source=self.name,
            day=_parse_date(item.get("calendarDate")) or _today(),
            consumed_ml=_as_int(item.get("valueInML") or item.get("consumed")),
            goal_ml=_as_int(item.get("goalInML") or item.get("goal")),
            raw=item,
        )

    def _to_hrv(self, item: dict) -> MetricPoint | None:
        # Shape: {calendarDate, lastNightAvg, weeklyAvg, ...}
        if not item.get("calendarDate"):
            return None
        return MetricPoint(
            source=self.name,
            day=_parse_date(item.get("calendarDate")) or _today(),
            metric="hrv",
            value=_as_float(item.get("lastNightAvg") or item.get("weeklyAvg")),
            raw=item,
        )

    # -------------------------------------------------------------- errors

    @staticmethod
    def _translate_auth(e: HttpError) -> ProviderAuthError:
        status = _http_status(e)
        # Try to surface Garmin's response body so we can see WHY a 5xx came
        # back — the default repr just gives "HTTP 500" with no explanation.
        body_hint = ""
        for attr in ("body", "text", "response", "message"):
            val = getattr(e, attr, None)
            if hasattr(val, "text"):
                val = val.text
            if val and isinstance(val, str):
                body_hint = val[:400]
                break
        if status in (401, 403):
            return ProviderAuthError(
                "Garmin rejected the Personal API key. Create a new key in "
                "Garmin Connect (Settings > Account > Personal API Token) and "
                "update .env."
            )
        return ProviderAuthError(
            f"Garmin token exchange failed ({status}): {e} "
            f"body={body_hint!r}"
        )

    @staticmethod
    def _translate_fetch(fn_name: str, e: HttpError) -> ProviderFetchError:
        status = _http_status(e)
        return ProviderFetchError(f"Garmin {fn_name} returned {status}: {e}")


# -- small helpers ----------------------------------------------------------

def _http_status(e: HttpError) -> int | None:
    for attr in ("status_code", "status", "code"):
        v = getattr(e, attr, None)
        if isinstance(v, int):
            return v
    return None


def _is_401(e: HttpError) -> bool:
    return _http_status(e) == 401


def _dig(d: Any, *keys: str) -> Any:
    """Safe nested lookup. Returns None if any key is missing or value is not a dict."""
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def _as_list(raw: Any) -> list[dict]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        for key in (
            "items", "data", "results",
            "activityList", "activities",
            "summaries", "dailySummaries",
            "sleepSummaries", "sleeps",
            "hrvSummaries",
        ):
            if isinstance(raw.get(key), list):
                return raw[key]
        return [raw]
    return []


def _parse_dt(s: Any) -> datetime | None:
    if not isinstance(s, str):
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _parse_date(s: Any) -> date | None:
    if not isinstance(s, str):
        return None
    try:
        return date.fromisoformat(s[:10])
    except (TypeError, ValueError):
        return None


def _as_int(v: Any) -> int | None:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _as_float(v: Any) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _meters_to_km(v: Any) -> float | None:
    f = _as_float(v)
    return round(f / 1000.0, 3) if f is not None else None


def _seconds_to_minutes(v: Any) -> float | None:
    f = _as_float(v)
    return round(f / 60.0, 2) if f is not None else None


def _seconds_to_hours(v: Any) -> float | None:
    f = _as_float(v)
    return round(f / 3600.0, 2) if f is not None else None


def _seconds_to_min(v: Any) -> int | None:
    f = _as_float(v)
    return int(round(f / 60.0)) if f is not None else None


def _ms_to_sec(v: Any) -> int | None:
    f = _as_float(v)
    return int(round(f / 1000.0)) if f is not None else None


def _today() -> date:
    from datetime import UTC
    return datetime.now(UTC).date()
