"""Stateless multi-carrier container tracking engine (Apify parallel batch + 17TRACK v2.4).

Supports two flexible production credential setups:
1. Single `APIFY_API_TOKEN` only: batches all containers across COSCO, OOCL, CMA CGM, and
   Evergreen Actors in parallel (including unknown leased containers in one concurrent wave).
2. `TRACK17_API_KEY` (+ optional `APIFY_API_TOKEN` for OOCL): queries COSCO/CMA/Evergreen/Maersk
   via 17TRACK v2.4 (`gettrackinfo` -> `register` -> `changecarrier` leased probing) and routes
   OOCL / unmatched leased boxes to Apify.
"""
from __future__ import annotations

import asyncio
import datetime
import os
import re
import urllib.request
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from typing import AsyncIterator, Optional
from urllib.parse import quote

import httpx

TRACK17_CARRIER_CODES: dict[str, int] = {
    "COSCO": 101512,
    "CMA CGM": 100755,
    "Evergreen": 101510,
    "Maersk": 100768,
    "MSC": 101079,
    "ONE": 100753,
    "Hapag-Lloyd": 101436,
    "ZIM": 101511,
}

LEASED_17TRACK_PROBE_ORDER: list[str] = ["COSCO", "CMA CGM", "Evergreen", "Maersk"]
OCEAN_ALLIANCE_CARRIERS: tuple[str, ...] = ("COSCO", "OOCL", "CMA CGM", "Evergreen")

PREFIX_TO_CARRIER: dict[str, str] = {
    # COSCO
    "CSNU": "COSCO",
    "CSGU": "COSCO",
    "CCLU": "COSCO",
    "CSLU": "COSCO",
    "CBHU": "COSCO",
    "COSU": "COSCO",
    # OOCL
    "OOCU": "OOCL",
    "OOLU": "OOCL",
    # CMA CGM & subsidiaries
    "CMAU": "CMA CGM",
    "ECMU": "CMA CGM",
    "CGMU": "CMA CGM",
    "AMCU": "CMA CGM",
    "ANNU": "CMA CGM",
    "APZU": "CMA CGM",
    "CNCU": "CMA CGM",
    # Evergreen
    "EGSU": "Evergreen",
    "EMCU": "Evergreen",
    "EITU": "Evergreen",
    "EGHU": "Evergreen",
    "EISU": "Evergreen",
    "HMCU": "Evergreen",
    # Maersk
    "MSKU": "Maersk",
    "MRKU": "Maersk",
    "MSMU": "Maersk",
    "MRSU": "Maersk",
    "SUDU": "Maersk",
    # MSC
    "MSCU": "MSC",
    "MEDU": "MSC",
    "MSDU": "MSC",
    # ONE
    "ONEU": "ONE",
    "NYKU": "ONE",
    "MOLU": "ONE",
    "KKLU": "ONE",
    # Hapag-Lloyd
    "HLCU": "Hapag-Lloyd",
    "HLXU": "Hapag-Lloyd",
    "HLBU": "Hapag-Lloyd",
    "UACU": "Hapag-Lloyd",
    # ZIM
    "ZIMU": "ZIM",
}

_DATE_EXTRACT_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})")


def _get_outbound_proxy() -> Optional[str]:
    """Detect HTTPS proxy from env vars or Windows system proxy settings for external APIs."""
    for env_key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
    sys_proxies = urllib.request.getproxies()
    return sys_proxies.get("https") or sys_proxies.get("http") or None


def infer_carrier_from_hints(
    container_no: str,
    *,
    explicit_carrier: str = "",
    vessel_voyage: str = "",
) -> tuple[str, bool]:
    """Return `(carrier_name_or_empty, is_leased_box)`."""
    prefix = container_no[:4].upper() if len(container_no) >= 4 else ""
    prefix_carrier = PREFIX_TO_CARRIER.get(prefix, "")
    is_leased = not bool(prefix_carrier)

    hint_text = f"{explicit_carrier} {vessel_voyage}".upper()
    if any(k in hint_text for k in ("COSCO", "中远", "CSCL")):
        return "COSCO", is_leased
    if any(k in hint_text for k in ("OOCL", "东方海外")):
        return "OOCL", is_leased
    if any(k in hint_text for k in ("CMA", "达飞", "ANL", "CNC")):
        return "CMA CGM", is_leased
    if any(k in hint_text for k in ("EVER", "长荣", "EMC", "ITAL")):
        return "Evergreen", is_leased
    if any(k in hint_text for k in ("MAERSK", "马士基", "MSK")):
        return "Maersk", is_leased
    if any(k in hint_text for k in ("MSC", "地中海")):
        return "MSC", is_leased
    if "ONE" in hint_text.split():
        return "ONE", is_leased

    return prefix_carrier, is_leased


def build_official_tracking_links(container_no: str, carrier: str = "") -> list[dict[str, str]]:
    """Build official portal jump URL(s) for manual fallback."""
    c = quote(container_no.strip().upper())
    catalog = {
        "COSCO": ("COSCO", "https://elines.coscoshipping.com/ebusiness/cargoTracking"),
        "OOCL": (
            "OOCL",
            "https://www.oocl.com/eng/ourservices/eservices/cargotracking/Pages/cargotracking.aspx",
        ),
        "CMA CGM": (
            "CMA CGM",
            f"https://www.cma-cgm.com/ebusiness/tracking/search?SearchBy=Container&Reference={c}",
        ),
        "Evergreen": ("Evergreen", "https://ct.shipmentlink.com/servlet/TDB1_CargoTracking.do"),
        "Maersk": ("Maersk", f"https://www.maersk.com/tracking/{c}"),
        "MSC": ("MSC", "https://www.msc.com/en/track-a-shipment"),
        "ONE": ("ONE", "https://ecomm.one-line.com/one-ecom/manage-shipment/cargo-tracking"),
    }
    if carrier in catalog:
        label, url = catalog[carrier]
        return [{"carrier": carrier, "label": label, "url": url}]

    return [
        {"carrier": k, "label": catalog[k][0], "url": catalog[k][1]}
        for k in OCEAN_ALLIANCE_CARRIERS
    ]


@dataclass
class ContainerTrackResult:
    container_no: str
    is_leased: bool
    inferred_carrier: str
    resolved_carrier: str
    query_status: str  # "found" | "not_found" | "unconfigured" | "error"
    latest_eta: str = ""  # YYYY-MM-DD
    is_actual_arrival: bool = False
    vessel_voyage: str = ""
    port_of_loading: str = ""
    port_of_discharge: str = ""
    latest_event: str = ""
    latest_event_time: str = ""
    source_provider: str = ""  # "17track" | "apify" | ""
    error_message: str = ""
    official_links: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


async def track_containers_stream(
    container_specs: list[dict[str, str]],
    *,
    track17_api_key: str = "",
    apify_api_token: str = "",
    apify_actors: Optional[dict[str, str]] = None,
) -> AsyncIterator[ContainerTrackResult]:
    """Yield `ContainerTrackResult` items progressively as live queries complete."""
    actors = apify_actors or {
        "OOCL": "memo23~oocl-cargo-tracking",
        "COSCO": "memo23~cosco-cargo-tracking-scraper",
        "CMA CGM": "memo23~cma-cgm-cargo-tracking",
        "Evergreen": "memo23~evergreen-cargo-tracking-scraper",
    }

    has_17track = bool(track17_api_key)
    has_apify = bool(apify_api_token)

    if not has_17track and not has_apify:
        for spec in container_specs:
            cno = spec["container_no"]
            carrier, is_leased = infer_carrier_from_hints(
                cno,
                explicit_carrier=spec.get("explicit_carrier", ""),
                vessel_voyage=spec.get("vessel_voyage", ""),
            )
            yield ContainerTrackResult(
                container_no=cno,
                is_leased=is_leased,
                inferred_carrier=carrier,
                resolved_carrier=carrier,
                query_status="unconfigured",
                official_links=build_official_tracking_links(cno, carrier),
            )
        return

    timeout = httpx.Timeout(connect=12.0, read=95.0, write=12.0, pool=12.0)
    async with httpx.AsyncClient(proxy=_get_outbound_proxy(), timeout=timeout) as client:
        # Mode A: Only Apify configured -> run all 4 Ocean Alliance batches concurrently!
        if has_apify and not has_17track:
            async for res in _track_all_via_apify_parallel(
                client,
                container_specs,
                actors=actors,
                api_token=apify_api_token,
            ):
                yield res
            return

        # Mode B: 17TRACK configured (+ optional Apify for OOCL and unmatched leased containers)
        track17_specs: list[tuple[dict[str, str], str, bool]] = []
        apify_oocl_specs: list[tuple[dict[str, str], str, bool]] = []

        for spec in container_specs:
            cno = spec["container_no"]
            carrier, is_leased = infer_carrier_from_hints(
                cno,
                explicit_carrier=spec.get("explicit_carrier", ""),
                vessel_voyage=spec.get("vessel_voyage", ""),
            )
            if carrier == "OOCL":
                if has_apify:
                    apify_oocl_specs.append((spec, carrier, is_leased))
                else:
                    yield ContainerTrackResult(
                        container_no=cno,
                        is_leased=is_leased,
                        inferred_carrier="OOCL",
                        resolved_carrier="OOCL",
                        query_status="unconfigured",
                        error_message="OOCL 需配置 Apify Token",
                        official_links=build_official_tracking_links(cno, "OOCL"),
                    )
            else:
                track17_specs.append((spec, carrier, is_leased))

        unmatched_leased_for_oocl: list[tuple[dict[str, str], str, bool]] = []

        for i in range(0, len(track17_specs), 40):
            batch = track17_specs[i : i + 40]
            batch_results = await _query_17track_batch(client, batch, api_key=track17_api_key)
            for (spec, carrier, is_leased), res in zip(batch, batch_results):
                if res.query_status != "found" and is_leased and not carrier and has_apify:
                    unmatched_leased_for_oocl.append((spec, "", True))
                else:
                    yield res

        all_oocl = apify_oocl_specs + unmatched_leased_for_oocl
        if all_oocl and has_apify:
            oocl_map = await _run_single_apify_actor(
                client,
                [s["container_no"] for s, _c, _il in all_oocl],
                carrier_label="OOCL",
                actor_id=actors["OOCL"],
                api_token=apify_api_token,
            )
            for spec, inf_c, is_leased in all_oocl:
                cno = spec["container_no"]
                res = oocl_map.get(cno)
                if res:
                    res.is_leased = is_leased
                    res.inferred_carrier = inf_c
                    yield res
                else:
                    yield ContainerTrackResult(
                        container_no=cno,
                        is_leased=is_leased,
                        inferred_carrier=inf_c,
                        resolved_carrier=inf_c,
                        query_status="not_found",
                        source_provider="apify",
                        official_links=build_official_tracking_links(cno, inf_c),
                    )


async def _track_all_via_apify_parallel(
    client: httpx.AsyncClient,
    container_specs: list[dict[str, str]],
    *,
    actors: dict[str, str],
    api_token: str,
) -> AsyncIterator[ContainerTrackResult]:
    """Batch-query COSCO, OOCL, CMA CGM, and Evergreen Actors concurrently on Apify."""
    carrier_batches: dict[str, list[str]] = defaultdict(list)
    meta_by_cno: dict[str, tuple[str, bool]] = {}
    leased_unknown_cnos: list[str] = []

    for spec in container_specs:
        cno = spec["container_no"]
        carrier, is_leased = infer_carrier_from_hints(
            cno,
            explicit_carrier=spec.get("explicit_carrier", ""),
            vessel_voyage=spec.get("vessel_voyage", ""),
        )
        meta_by_cno[cno] = (carrier, is_leased)
        if carrier in actors:
            carrier_batches[carrier].append(cno)
            # COSCO and OOCL share equipment pools (e.g. OOCU boxes booked on COSCO);
            # cross-check OOCL boxes on COSCO and vice-versa in the same parallel wave.
            if carrier == "OOCL" and "COSCO" in actors:
                carrier_batches["COSCO"].append(cno)
        elif not carrier:
            # Unknown leased box or SO number -> fan out concurrently across all 4 Ocean Alliance Actors
            leased_unknown_cnos.append(cno)
            for oa in OCEAN_ALLIANCE_CARRIERS:
                if oa in actors:
                    carrier_batches[oa].append(cno)

    tasks = []
    for carrier_name, cnos in carrier_batches.items():
        if not cnos:
            continue
        unique_cnos = list(dict.fromkeys(cnos))
        tasks.append(
            asyncio.create_task(
                _run_single_apify_actor(
                    client,
                    unique_cnos,
                    carrier_label=carrier_name,
                    actor_id=actors[carrier_name],
                    api_token=api_token,
                )
            )
        )

    emitted: set[str] = set()
    partial_no_eta: dict[str, ContainerTrackResult] = {}
    errors_by_cno: dict[str, str] = {}

    for coro in asyncio.as_completed(tasks):
        actor_results = await coro
        for cno, res in actor_results.items():
            if cno in emitted:
                continue
            inf_c, is_leased = meta_by_cno.get(cno, ("", False))
            res.is_leased = is_leased
            res.inferred_carrier = inf_c
            if res.query_status == "found":
                emitted.add(cno)
                partial_no_eta.pop(cno, None)
                yield res
            elif res.query_status == "no_eta":
                # Matched carrier (e.g. COSCO/Evergreen container-only move), hold briefly in case
                # a co-loading partner (e.g. CMA CGM) returns a full ETA in another parallel task.
                partial_no_eta[cno] = res
            elif res.query_status == "error":
                errors_by_cno[cno] = res.error_message

    # Same-vessel ETA inference within the current batch:
    # If Evergreen returned `EVER ATOP` without ETA while CMA CGM returned `EVER ATOP -> 2027-01-31`
    # in the same query, propagate not needed unless exact vessel matches, keep transparent!
    for cno, partial_res in partial_no_eta.items():
        if cno not in emitted:
            emitted.add(cno)
            yield partial_res

    # Emit remaining unmatched containers
    for spec in container_specs:
        cno = spec["container_no"]
        if cno in emitted:
            continue
        inf_c, is_leased = meta_by_cno.get(cno, ("", False))
        err = errors_by_cno.get(cno, "")
        yield ContainerTrackResult(
            container_no=cno,
            is_leased=is_leased,
            inferred_carrier=inf_c,
            resolved_carrier=inf_c,
            query_status="error" if err else "not_found",
            source_provider="apify",
            error_message=err,
            official_links=build_official_tracking_links(cno, inf_c),
        )


async def _run_single_apify_actor(
    client: httpx.AsyncClient,
    numbers: list[str],
    *,
    carrier_label: str,
    actor_id: str,
    api_token: str,
) -> dict[str, ContainerTrackResult]:
    """Invoke one Apify Actor batch (`{"trackingNumbers": numbers}`) and parse dataset items."""
    url = f"https://api.apify.com/v2/acts/{actor_id}/run-sync-get-dataset-items"
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
    }
    # Strictly only send `trackingNumbers` (`additionalProperties: false` on memo23 schemas)
    payload = {"trackingNumbers": numbers}

    out: dict[str, ContainerTrackResult] = {}
    try:
        resp = await client.post(url, headers=headers, json=payload, timeout=85.0)
        if resp.status_code in (401, 403):
            msg = "Apify Token 无效或免费额度已用完"
            return {
                cno: ContainerTrackResult(
                    container_no=cno,
                    is_leased=False,
                    inferred_carrier=carrier_label,
                    resolved_carrier=carrier_label,
                    query_status="error",
                    source_provider="apify",
                    error_message=msg,
                    official_links=build_official_tracking_links(cno, carrier_label),
                )
                for cno in numbers
            }
        if resp.status_code == 402:
            msg = "Apify 当月额度不足"
            return {
                cno: ContainerTrackResult(
                    container_no=cno,
                    is_leased=False,
                    inferred_carrier=carrier_label,
                    resolved_carrier=carrier_label,
                    query_status="error",
                    source_provider="apify",
                    error_message=msg,
                    official_links=build_official_tracking_links(cno, carrier_label),
                )
                for cno in numbers
            }
        if resp.status_code == 400 and "run-failed" in resp.text:
            # memo23 actors exit with run-failed HTTP 400 when 0 tracking records match that carrier
            return {
                cno: ContainerTrackResult(
                    container_no=cno,
                    is_leased=False,
                    inferred_carrier=carrier_label,
                    resolved_carrier=carrier_label,
                    query_status="not_found",
                    source_provider="apify",
                    official_links=build_official_tracking_links(cno, carrier_label),
                )
                for cno in numbers
            }
        if resp.status_code not in (200, 201):
            msg = f"{carrier_label} 查询接口返回 HTTP {resp.status_code}"
            return {
                cno: ContainerTrackResult(
                    container_no=cno,
                    is_leased=False,
                    inferred_carrier=carrier_label,
                    resolved_carrier=carrier_label,
                    query_status="error",
                    source_provider="apify",
                    error_message=msg,
                    official_links=build_official_tracking_links(cno, carrier_label),
                )
                for cno in numbers
            }

        items = resp.json()
        if isinstance(items, list):
            for it in items:
                if not isinstance(it, dict):
                    continue
                cno = str(
                    it.get("trackingNumber")
                    or it.get("containerNumber")
                    or it.get("number")
                    or ""
                ).strip().upper()
                if not cno:
                    continue
                parsed = _parse_apify_item(cno, it, carrier_label=carrier_label)
                if parsed is not None:
                    out[cno] = parsed
    except httpx.HTTPError as exc:
        msg = f"{carrier_label} 查询连接超时：{exc}"
        return {
            cno: ContainerTrackResult(
                container_no=cno,
                is_leased=False,
                inferred_carrier=carrier_label,
                resolved_carrier=carrier_label,
                query_status="error",
                source_provider="apify",
                error_message=msg,
                official_links=build_official_tracking_links(cno, carrier_label),
            )
            for cno in numbers
        }

    for cno in numbers:
        if cno not in out:
            out[cno] = ContainerTrackResult(
                container_no=cno,
                is_leased=False,
                inferred_carrier=carrier_label,
                resolved_carrier=carrier_label,
                query_status="not_found",
                source_provider="apify",
                official_links=build_official_tracking_links(cno, carrier_label),
            )
    return out


def _parse_apify_item(cno: str, it: dict, *, carrier_label: str) -> Optional[ContainerTrackResult]:
    if it.get("found") is False:
        return None

    raw_eta = str(
        it.get("arrivalTime")
        or it.get("finalDestinationEta")
        or it.get("eta")
        or it.get("estimatedArrival")
        or it.get("date")
        or ""
    )
    m_eta = _DATE_EXTRACT_RE.search(raw_eta)
    latest_eta = m_eta.group(1) if m_eta else ""

    status_raw = str(it.get("latestStatus") or it.get("status") or it.get("latestEvent") or "").strip()
    if not latest_eta and not status_raw:
        return None

    status_lower = status_raw.lower()
    is_actual = (
        bool(it.get("arrivalIsActual"))
        or bool(it.get("delivered"))
        or any(
            w in status_lower
            for w in (
                "discharged",
                "gate out",
                "gate-out",
                "empty return",
                "delivered",
                "completed",
                "arrived at destination",
                "unloaded from vessel at pod",
            )
        )
    )

    ev_time = str(it.get("latestEventTime") or it.get("latestDate") or "")[:16].replace("T", " ")
    # When container has already arrived / gated out at destination hub (e.g. COSCO Gate-out from Final Hub)
    # and carrier omits `eta`, use the actual arrival/gate-out date!
    if is_actual and not latest_eta and ev_time:
        m_act = _DATE_EXTRACT_RE.search(ev_time)
        if m_act:
            latest_eta = m_act.group(1)

    vname = str(it.get("vesselName") or it.get("vessel") or "").strip()
    voy = str(it.get("voyage") or "").strip()
    vv = f"{vname} {voy}".strip()

    pod = str(
        it.get("portOfDischarge")
        or it.get("dischargePort")
        or it.get("destination")
        or it.get("location")
        or ""
    ).strip()
    pol = str(it.get("portOfLoading") or it.get("loadingPort") or it.get("origin") or "").strip()
    ev_loc = str(it.get("latestEventLocation") or it.get("latestLocation") or "").strip()

    qstatus = "found" if latest_eta else "no_eta"

    return ContainerTrackResult(
        container_no=cno,
        is_leased=False,
        inferred_carrier=carrier_label,
        resolved_carrier=carrier_label,
        query_status=qstatus,
        latest_eta=latest_eta,
        is_actual_arrival=is_actual,
        vessel_voyage=vv,
        port_of_loading=pol,
        port_of_discharge=pod,
        latest_event=f"{ev_loc} {status_raw}".strip(),
        latest_event_time=ev_time,
        source_provider="apify",
        official_links=build_official_tracking_links(cno, carrier_label),
    )


async def _query_17track_batch(
    client: httpx.AsyncClient,
    batch: list[tuple[dict[str, str], str, bool]],
    *,
    api_key: str,
) -> list[ContainerTrackResult]:
    """Query 17TRACK v2.4: `gettrackinfo` (0 quota) -> `register` (with retry polling) -> `changecarrier`."""
    headers = {"17token": api_key, "Content-Type": "application/json"}
    results_map: dict[str, ContainerTrackResult] = {}

    get_payload = []
    for spec, carrier, _is_leased in batch:
        item: dict[str, object] = {"number": spec["container_no"]}
        if carrier in TRACK17_CARRIER_CODES:
            item["carrier"] = TRACK17_CARRIER_CODES[carrier]
        get_payload.append(item)

    try:
        resp = await client.post(
            "https://api.17track.net/track/v2.4/gettrackinfo",
            headers=headers,
            json=get_payload,
        )
        if resp.status_code == 200:
            body = resp.json()
            if body.get("code") == 0:
                for acc in (body.get("data") or {}).get("accepted") or []:
                    num = str(acc.get("number") or "").upper()
                    parsed = _parse_17track_item(acc)
                    if parsed and parsed.query_status == "found":
                        results_map[num] = parsed
            else:
                err_msg = f"17TRACK 错误码 {body.get('code')}"
                return [
                    ContainerTrackResult(
                        container_no=s["container_no"],
                        is_leased=il,
                        inferred_carrier=c,
                        resolved_carrier=c,
                        query_status="error",
                        source_provider="17track",
                        error_message=err_msg,
                        official_links=build_official_tracking_links(s["container_no"], c),
                    )
                    for s, c, il in batch
                ]
        elif resp.status_code in (401, 403):
            return [
                ContainerTrackResult(
                    container_no=s["container_no"],
                    is_leased=il,
                    inferred_carrier=c,
                    resolved_carrier=c,
                    query_status="error",
                    source_provider="17track",
                    error_message="17TRACK API Key 无效",
                    official_links=build_official_tracking_links(s["container_no"], c),
                )
                for s, c, il in batch
            ]
    except httpx.HTTPError as exc:
        return [
            ContainerTrackResult(
                container_no=s["container_no"],
                is_leased=il,
                inferred_carrier=c,
                resolved_carrier=c,
                query_status="error",
                source_provider="17track",
                error_message=f"连接 17TRACK 异常：{exc}",
                official_links=build_official_tracking_links(s["container_no"], c),
            )
            for s, c, il in batch
        ]

    missing = [(s, c, il) for s, c, il in batch if s["container_no"] not in results_map]
    if missing:
        reg_payload = [
            {
                "number": s["container_no"],
                "carrier": TRACK17_CARRIER_CODES[c if c in TRACK17_CARRIER_CODES else LEASED_17TRACK_PROBE_ORDER[0]],
            }
            for s, c, _il in missing
        ]
        try:
            await client.post("https://api.17track.net/track/v2.4/register", headers=headers, json=reg_payload)
            for _attempt in range(3):
                await asyncio.sleep(2.5)
                still = [{"number": s["container_no"]} for s, _c, _il in missing if s["container_no"] not in results_map]
                if not still:
                    break
                resp2 = await client.post("https://api.17track.net/track/v2.4/gettrackinfo", headers=headers, json=still)
                if resp2.status_code == 200 and resp2.json().get("code") == 0:
                    for acc in (resp2.json().get("data") or {}).get("accepted") or []:
                        num = str(acc.get("number") or "").upper()
                        parsed = _parse_17track_item(acc)
                        if parsed and parsed.query_status == "found":
                            results_map[num] = parsed
        except httpx.HTTPError:
            pass

    still_missing_leased = [
        (s, c, il)
        for s, c, il in missing
        if s["container_no"] not in results_map and il and not c
    ]
    if still_missing_leased:
        prev_code = TRACK17_CARRIER_CODES[LEASED_17TRACK_PROBE_ORDER[0]]
        for next_carrier in LEASED_17TRACK_PROBE_ORDER[1:]:
            next_code = TRACK17_CARRIER_CODES[next_carrier]
            cc_payload = [
                {"number": s["container_no"], "carrier_old": prev_code, "carrier_new": next_code}
                for s, _c, _il in still_missing_leased
                if s["container_no"] not in results_map
            ]
            if not cc_payload:
                break
            try:
                await client.post("https://api.17track.net/track/v2.4/changecarrier", headers=headers, json=cc_payload)
                await asyncio.sleep(2.5)
                gf_payload = [{"number": item["number"], "carrier": next_code} for item in cc_payload]
                resp_probe = await client.post("https://api.17track.net/track/v2.4/gettrackinfo", headers=headers, json=gf_payload)
                if resp_probe.status_code == 200 and resp_probe.json().get("code") == 0:
                    for acc in (resp_probe.json().get("data") or {}).get("accepted") or []:
                        num = str(acc.get("number") or "").upper()
                        parsed = _parse_17track_item(acc)
                        if parsed and parsed.query_status == "found":
                            results_map[num] = parsed
            except httpx.HTTPError:
                break
            prev_code = next_code

    final_out: list[ContainerTrackResult] = []
    for s, c, il in batch:
        cno = s["container_no"]
        if cno in results_map:
            r = results_map[cno]
            r.is_leased = il
            r.inferred_carrier = c
            if not r.resolved_carrier:
                r.resolved_carrier = c
            r.official_links = build_official_tracking_links(cno, r.resolved_carrier or c)
            final_out.append(r)
        else:
            final_out.append(
                ContainerTrackResult(
                    container_no=cno,
                    is_leased=il,
                    inferred_carrier=c,
                    resolved_carrier=c,
                    query_status="not_found",
                    source_provider="17track",
                    official_links=build_official_tracking_links(cno, c),
                )
            )
    return final_out


def _parse_17track_item(acc: dict) -> Optional[ContainerTrackResult]:
    num = str(acc.get("number") or "").upper()
    carrier_code = int(acc.get("carrier") or 0)
    code_to_name = {v: k for k, v in TRACK17_CARRIER_CODES.items()}
    resolved_carrier = code_to_name.get(carrier_code, "")

    track_info = acc.get("track_info") or {}
    latest_status_obj = track_info.get("latest_status") or {}
    status_str = str(latest_status_obj.get("status") or "")
    if not track_info or status_str in ("", "NotFound"):
        return None

    shipping_info = track_info.get("shipping_info") or {}
    edd = shipping_info.get("estimated_delivery_date") or {}
    time_metrics = track_info.get("time_metrics") or {}
    tm_edd = time_metrics.get("estimated_delivery_date") or {}

    raw_eta = edd.get("to") or edd.get("from") or tm_edd.get("to") or tm_edd.get("from") or ""
    m_eta = _DATE_EXTRACT_RE.search(str(raw_eta))
    latest_eta = m_eta.group(1) if m_eta else ""

    latest_event_obj = track_info.get("latest_event") or {}
    latest_desc = str(latest_event_obj.get("description") or "")
    latest_loc = str(latest_event_obj.get("location") or "")
    latest_time = str(latest_event_obj.get("time_iso") or latest_event_obj.get("time_utc") or "")[:16].replace("T", " ")

    recipient_addr = shipping_info.get("recipient_address") or {}
    pod = str(recipient_addr.get("city") or recipient_addr.get("country") or latest_loc or "")

    is_arrived = status_str == "Delivered"
    if is_arrived and not latest_eta and latest_time:
        m_ev = _DATE_EXTRACT_RE.search(latest_time)
        if m_ev:
            latest_eta = m_ev.group(1)

    return ContainerTrackResult(
        container_no=num,
        is_leased=False,
        inferred_carrier=resolved_carrier,
        resolved_carrier=resolved_carrier,
        query_status="found",
        latest_eta=latest_eta,
        is_actual_arrival=is_arrived,
        port_of_discharge=pod,
        latest_event=f"{latest_loc} {latest_desc}".strip(),
        latest_event_time=latest_time,
        source_provider="17track",
    )
