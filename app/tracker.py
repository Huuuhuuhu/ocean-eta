"""Stateless multi-carrier container tracking engine (17TRACK v2.4 + Apify fallback + Demo mode).

Design goals:
- Zero local database cache required (`无需做缓存`): relies on 17TRACK's per-shipment quota
  where `gettrackinfo` is free & instant (~0.3s) for already-registered containers, and
  uses `/changecarrier` to probe leased containers across Ocean Alliance carriers without
  consuming extra registration quota.
- Routes `OOCL` (and optional fallback) to Apify's un-carded free tier (`memo23~oocl-cargo-tracking`).
- Supports optional `demo` preview mode (explicitly labeled) so the UI can be previewed before
  API keys are configured.
"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import re
from dataclasses import asdict, dataclass, field
from typing import AsyncIterator, Callable, Optional
from urllib.parse import quote

import httpx

# 17TRACK v2.4 official numeric carrier codes verified from `apicarrier.all.json`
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

# Ocean Alliance probe sequence for unknown leased containers on 17TRACK
LEASED_17TRACK_PROBE_ORDER: list[str] = ["COSCO", "CMA CGM", "Evergreen", "Maersk"]

# Container BIC prefix -> Carrier mapping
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


def infer_carrier_from_hints(
    container_no: str,
    *,
    explicit_carrier: str = "",
    vessel_voyage: str = "",
) -> tuple[str, bool]:
    """Return `(carrier_name_or_empty, is_leased_box)`.

    `is_leased_box` is True when the 4-letter BIC prefix does not belong to an operating carrier.
    """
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
    """Build 1-click official portal links for quick manual verification."""
    c = quote(container_no.strip().upper())
    catalog = {
        "COSCO": ("COSCO 官网", "https://elines.coscoshipping.com/ebusiness/cargoTracking"),
        "OOCL": (
            "OOCL 官网",
            f"https://www.oocl.com/eng/ourservices/eservices/cargotracking/Pages/cargotracking.aspx",
        ),
        "CMA CGM": (
            "达飞官网",
            f"https://www.cma-cgm.com/ebusiness/tracking/search?SearchBy=Container&Reference={c}",
        ),
        "Evergreen": ("长荣官网", "https://ct.shipmentlink.com/servlet/TDB1_CargoTracking.do"),
        "Maersk": ("马士基官网", f"https://www.maersk.com/tracking/{c}"),
        "MSC": ("MSC 官网", "https://www.msc.com/en/track-a-shipment"),
        "ONE": ("ONE 官网", "https://ecomm.one-line.com/one-ecom/manage-shipment/cargo-tracking"),
    }
    if carrier in catalog:
        label, url = catalog[carrier]
        return [{"carrier": carrier, "label": label, "url": url}]

    # Unknown / leased container: offer the 4 Ocean Alliance quick portals
    return [
        {"carrier": k, "label": catalog[k][0], "url": catalog[k][1]}
        for k in ("COSCO", "OOCL", "CMA CGM", "Evergreen")
    ]


@dataclass
class ContainerTrackResult:
    container_no: str
    is_leased: bool
    inferred_carrier: str
    resolved_carrier: str
    query_status: str  # "found" | "not_found" | "unconfigured" | "error" | "demo"
    latest_eta: str = ""  # YYYY-MM-DD
    is_actual_arrival: bool = False  # True if ATA (already arrived at POD)
    vessel_voyage: str = ""
    port_of_loading: str = ""
    port_of_discharge: str = ""
    latest_event: str = ""
    latest_event_time: str = ""
    source_provider: str = ""  # "17track" | "apify" | "demo" | ""
    error_message: str = ""
    official_links: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def compute_days_diff(table_eta: str, latest_eta: str) -> Optional[int]:
    """Return `(latest_eta - table_eta)` in days: >0 means delayed, <0 means early, 0 unchanged."""
    if not table_eta or not latest_eta:
        return None
    try:
        d_table = datetime.date.fromisoformat(table_eta[:10])
        d_latest = datetime.date.fromisoformat(latest_eta[:10])
        return (d_latest - d_table).days
    except ValueError:
        return None


async def track_containers_stream(
    container_specs: list[dict[str, str]],
    *,
    mode: str = "live",
    track17_api_key: str = "",
    apify_api_token: str = "",
    apify_actors: Optional[dict[str, str]] = None,
) -> AsyncIterator[ContainerTrackResult]:
    """Yield `ContainerTrackResult` items progressively as tracking completes.

    Each spec in `container_specs` has keys:
    `container_no`, `explicit_carrier`, `vessel_voyage`, `sample_table_eta`.
    """
    actors = apify_actors or {
        "OOCL": "memo23~oocl-cargo-tracking",
        "COSCO": "alpha-scraper~cosco-container-tracking-scraper",
        "CMA CGM": "memo23~cma-cgm-cargo-tracking",
        "Evergreen": "memo23~evergreen-cargo-tracking-scraper",
    }

    if mode == "demo":
        for spec in container_specs:
            await asyncio.sleep(0.04)  # Smooth visual streaming in preview
            yield _simulate_demo_result(spec)
        return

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

    # Group containers by target engine
    track17_specs: list[tuple[dict[str, str], str, bool]] = []
    apify_oocl_specs: list[tuple[dict[str, str], str, bool]] = []
    apify_other_specs: list[tuple[dict[str, str], str, bool]] = []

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
                # No Apify token configured for OOCL
                yield ContainerTrackResult(
                    container_no=cno,
                    is_leased=is_leased,
                    inferred_carrier="OOCL",
                    resolved_carrier="OOCL",
                    query_status="unconfigured",
                    error_message="OOCL 需配置免绑卡 Apify 免费 Token",
                    official_links=build_official_tracking_links(cno, "OOCL"),
                )
        elif has_17track:
            track17_specs.append((spec, carrier, is_leased))
        else:
            # Only Apify token is provided, route all supported lines via Apify
            apify_other_specs.append((spec, carrier, is_leased))

    timeout = httpx.Timeout(connect=10.0, read=45.0, write=10.0, pool=10.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        unmatched_leased_for_oocl: list[tuple[dict[str, str], str, bool]] = []

        # 1. Execute 17TRACK v2.4 batches (up to 40 per batch)
        if track17_specs:
            for i in range(0, len(track17_specs), 40):
                batch = track17_specs[i : i + 40]
                batch_results = await _query_17track_batch(client, batch, api_key=track17_api_key)
                for (spec, carrier, is_leased), res in zip(batch, batch_results):
                    if res.query_status != "found" and is_leased and not carrier and has_apify:
                        # 17TRACK didn't find this leased container on COSCO/CMA/Evergreen/Maersk -> try OOCL on Apify!
                        unmatched_leased_for_oocl.append((spec, "OOCL", True))
                    else:
                        yield res

        # 2. Execute Apify OOCL (explicit OOCL + leased containers unmatched on 17TRACK)
        all_oocl = apify_oocl_specs + unmatched_leased_for_oocl
        if all_oocl and has_apify:
            oocl_actor = actors.get("OOCL", "memo23~oocl-cargo-tracking")
            oocl_results = await _query_apify_actor_batch(
                client,
                all_oocl,
                carrier_label="OOCL",
                actor_id=oocl_actor,
                api_token=apify_api_token,
            )
            for res in oocl_results:
                yield res

        # 3. If user only configured Apify (no 17TRACK), route remaining containers via Apify actors
        if apify_other_specs and has_apify:
            for spec, carrier, is_leased in apify_other_specs:
                candidates = [carrier] if carrier in actors else ["COSCO", "CMA CGM", "Evergreen", "OOCL"]
                matched_res: Optional[ContainerTrackResult] = None
                for cand in candidates:
                    act_id = actors.get(cand, "")
                    if not act_id:
                        continue
                    res_list = await _query_apify_actor_batch(
                        client,
                        [(spec, cand, is_leased)],
                        carrier_label=cand,
                        actor_id=act_id,
                        api_token=apify_api_token,
                    )
                    if res_list and res_list[0].query_status == "found":
                        matched_res = res_list[0]
                        break
                    if res_list:
                        matched_res = res_list[0]
                if matched_res:
                    yield matched_res


async def _query_17track_batch(
    client: httpx.AsyncClient,
    batch: list[tuple[dict[str, str], str, bool]],
    *,
    api_key: str,
) -> list[ContainerTrackResult]:
    """Query 17TRACK v2.4 statelessly: `gettrackinfo` first (0 quota), then `register` / `changecarrier`."""
    headers = {"17token": api_key, "Content-Type": "application/json"}
    results_map: dict[str, ContainerTrackResult] = {}

    # Step A: Check already-registered containers via `gettrackinfo` (consumes 0 quota!)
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
                accepted = (body.get("data") or {}).get("accepted") or []
                for acc in accepted:
                    num = str(acc.get("number") or "").upper()
                    parsed = _parse_17track_item(acc)
                    if parsed and parsed.query_status == "found":
                        results_map[num] = parsed
            else:
                err_msg = f"17TRACK 接口返回错误码 {body.get('code')}"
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
                    error_message="17TRACK API Key 无效或无权限",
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
                error_message=f"连接 17TRACK 超时或网络异常：{exc}",
                official_links=build_official_tracking_links(s["container_no"], c),
            )
            for s, c, il in batch
        ]

    # Step B: Register missing containers
    missing = [(s, c, il) for s, c, il in batch if s["container_no"] not in results_map]
    if missing:
        reg_payload = []
        for s, c, _il in missing:
            target_carrier = c if c in TRACK17_CARRIER_CODES else LEASED_17TRACK_PROBE_ORDER[0]
            reg_payload.append(
                {
                    "number": s["container_no"],
                    "carrier": TRACK17_CARRIER_CODES[target_carrier],
                }
            )
        try:
            await client.post(
                "https://api.17track.net/track/v2.4/register",
                headers=headers,
                json=reg_payload,
            )
            await asyncio.sleep(1.2)
            # Re-fetch after registration
            re_payload = [{"number": s["container_no"]} for s, _c, _il in missing]
            resp2 = await client.post(
                "https://api.17track.net/track/v2.4/gettrackinfo",
                headers=headers,
                json=re_payload,
            )
            if resp2.status_code == 200 and resp2.json().get("code") == 0:
                for acc in (resp2.json().get("data") or {}).get("accepted") or []:
                    num = str(acc.get("number") or "").upper()
                    parsed = _parse_17track_item(acc)
                    if parsed and parsed.query_status == "found":
                        results_map[num] = parsed
        except httpx.HTTPError:
            pass

    # Step C: For unknown leased containers still not found, probe remaining carriers via `/changecarrier` (0 extra quota!)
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
                {
                    "number": s["container_no"],
                    "carrier_old": prev_code,
                    "carrier_new": next_code,
                }
                for s, _c, _il in still_missing_leased
                if s["container_no"] not in results_map
            ]
            if not cc_payload:
                break
            try:
                await client.post(
                    "https://api.17track.net/track/v2.4/changecarrier",
                    headers=headers,
                    json=cc_payload,
                )
                await asyncio.sleep(1.2)
                gf_payload = [{"number": item["number"], "carrier": next_code} for item in cc_payload]
                resp_probe = await client.post(
                    "https://api.17track.net/track/v2.4/gettrackinfo",
                    headers=headers,
                    json=gf_payload,
                )
                if resp_probe.status_code == 200 and resp_probe.json().get("code") == 0:
                    for acc in (resp_probe.json().get("data") or {}).get("accepted") or []:
                        num = str(acc.get("number") or "").upper()
                        parsed = _parse_17track_item(acc)
                        if parsed and parsed.query_status == "found":
                            results_map[num] = parsed
            except httpx.HTTPError:
                break
            prev_code = next_code

    # Assemble final ordered list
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

    raw_eta = (
        edd.get("to")
        or edd.get("from")
        or tm_edd.get("to")
        or tm_edd.get("from")
        or ""
    )
    m_eta = _DATE_EXTRACT_RE.search(str(raw_eta))
    latest_eta = m_eta.group(1) if m_eta else ""

    latest_event_obj = track_info.get("latest_event") or {}
    latest_desc = str(latest_event_obj.get("description") or "")
    latest_loc = str(latest_event_obj.get("location") or "")
    latest_time = str(latest_event_obj.get("time_iso") or latest_event_obj.get("time_utc") or "")[:16].replace("T", " ")

    recipient_addr = (shipping_info.get("recipient_address") or {})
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
        latest_event=f"{latest_loc} · {latest_desc}".strip(" ·"),
        latest_event_time=latest_time,
        source_provider="17track",
    )


async def _query_apify_actor_batch(
    client: httpx.AsyncClient,
    specs: list[tuple[dict[str, str], str, bool]],
    *,
    carrier_label: str,
    actor_id: str,
    api_token: str,
) -> list[ContainerTrackResult]:
    """Call an Apify container tracking Actor synchronously and normalize dataset items."""
    numbers = [s["container_no"] for s, _c, _il in specs]
    url = f"https://api.apify.com/v2/acts/{actor_id}/run-sync-get-dataset-items"
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
    }
    payload = {"trackingNumbers": numbers, "containers": numbers}

    items_by_no: dict[str, dict] = {}
    error_text = ""
    try:
        resp = await client.post(url, headers=headers, json=payload, timeout=55.0)
        if resp.status_code in (200, 201):
            items = resp.json()
            if isinstance(items, list):
                for it in items:
                    if isinstance(it, dict):
                        k = str(
                            it.get("trackingNumber")
                            or it.get("containerNumber")
                            or it.get("number")
                            or ""
                        ).strip().upper()
                        if k:
                            items_by_no[k] = it
        elif resp.status_code in (401, 403):
            error_text = "Apify Token 无效或当月免费额度已耗尽"
        else:
            error_text = f"Apify 接口返回 HTTP {resp.status_code}"
    except httpx.HTTPError as exc:
        error_text = f"连接 Apify 超时或异常：{exc}"

    out: list[ContainerTrackResult] = []
    for s, inf_c, il in specs:
        cno = s["container_no"]
        if error_text:
            out.append(
                ContainerTrackResult(
                    container_no=cno,
                    is_leased=il,
                    inferred_carrier=inf_c,
                    resolved_carrier=carrier_label,
                    query_status="error",
                    source_provider="apify",
                    error_message=error_text,
                    official_links=build_official_tracking_links(cno, carrier_label),
                )
            )
            continue

        it = items_by_no.get(cno)
        found = bool(it and it.get("found", True) and (it.get("arrivalTime") or it.get("eta") or it.get("latestEvent") or it.get("status")))
        if not it or not found:
            out.append(
                ContainerTrackResult(
                    container_no=cno,
                    is_leased=il,
                    inferred_carrier=inf_c,
                    resolved_carrier=inf_c,
                    query_status="not_found",
                    source_provider="apify",
                    official_links=build_official_tracking_links(cno, inf_c),
                )
            )
            continue

        raw_eta = str(
            it.get("arrivalTime")
            or it.get("finalDestinationEta")
            or it.get("eta")
            or it.get("estimatedArrival")
            or ""
        )
        m_eta = _DATE_EXTRACT_RE.search(raw_eta)
        latest_eta = m_eta.group(1) if m_eta else ""
        is_actual = bool(it.get("arrivalIsActual")) or str(it.get("status") or "").lower() in ("arrived", "delivered", "completed", "discharged")
        vname = str(it.get("vesselName") or it.get("vessel") or "").strip()
        voy = str(it.get("voyage") or "").strip()
        vv = f"{vname} / {voy}".strip(" /")
        pod = str(it.get("portOfDischarge") or it.get("destination") or "").strip()
        pol = str(it.get("portOfLoading") or it.get("origin") or "").strip()
        ev = str(it.get("latestEvent") or it.get("status") or "").strip()
        ev_loc = str(it.get("latestEventLocation") or "").strip()
        ev_time = str(it.get("latestEventTime") or "")[:16].replace("T", " ")

        out.append(
            ContainerTrackResult(
                container_no=cno,
                is_leased=il,
                inferred_carrier=inf_c,
                resolved_carrier=carrier_label,
                query_status="found",
                latest_eta=latest_eta,
                is_actual_arrival=is_actual,
                vessel_voyage=vv,
                port_of_loading=pol,
                port_of_discharge=pod,
                latest_event=f"{ev_loc} · {ev}".strip(" ·"),
                latest_event_time=ev_time,
                source_provider="apify",
                official_links=build_official_tracking_links(cno, carrier_label),
            )
        )
    return out


def _simulate_demo_result(spec: dict[str, str]) -> ContainerTrackResult:
    """Deterministic preview simulation (explicitly tagged `demo`) for UI review before API keys."""
    cno = spec["container_no"]
    carrier, is_leased = infer_carrier_from_hints(
        cno,
        explicit_carrier=spec.get("explicit_carrier", ""),
        vessel_voyage=spec.get("vessel_voyage", ""),
    )
    h = int(hashlib.md5(cno.encode("ascii")).hexdigest()[:8], 16)
    demo_carriers = ["COSCO", "OOCL", "CMA CGM", "Evergreen"]
    resolved = carrier or demo_carriers[h % len(demo_carriers)]

    vessels_by_carrier = {
        "COSCO": ["COSCO SHIPPING PISCES / 029W", "COSCO SHIPPING SOLAR / 034W", "CSCL GLOBE / 061W"],
        "OOCL": ["OOCL FRANCE / 051W", "OOCL HONG KONG / 042W", "OOCL GERMANY / 038W"],
        "CMA CGM": ["CMA CGM JACQUES SAADE / 0FL3JW1MA", "CMA CGM LOUVRE / 0FM1NW1MA"],
        "Evergreen": ["EVER ALOT / 1309-006W", "EVER GOODS / 1412-004W"],
        "Maersk": ["MADRID MAERSK / 502W"],
    }
    pods = ["Rotterdam, NL", "Antwerp, BE", "Hamburg, DE", "Gdansk, PL", "Felixstowe, UK"]
    vlist = vessels_by_carrier.get(resolved, ["OCEAN ALLIANCE VESSEL / 012W"])
    vessel = vlist[h % len(vlist)]
    pod = pods[(h >> 3) % len(pods)]

    base_eta_str = spec.get("sample_table_eta") or datetime.date.today().isoformat()
    try:
        base_dt = datetime.date.fromisoformat(base_eta_str[:10])
    except ValueError:
        base_dt = datetime.date.today() + datetime.timedelta(days=14)

    # Create realistic distribution: delayed (+3, +5, +7), early (-2), on-time (0), arrived, 1 unfound
    bucket = h % 10
    if bucket == 9:
        return ContainerTrackResult(
            container_no=cno,
            is_leased=is_leased,
            inferred_carrier=carrier,
            resolved_carrier="",
            query_status="not_found",
            source_provider="demo",
            latest_event="演示：模拟船司暂未录入或冷门船司待人工核对",
            official_links=build_official_tracking_links(cno, carrier),
        )

    offsets = [4, 0, -2, 6, 0, 3, -1, 5, 0]
    offset_days = offsets[bucket]
    sim_dt = base_dt + datetime.timedelta(days=offset_days)
    today = datetime.date.today()
    is_actual = sim_dt <= today + datetime.timedelta(days=2) and (bucket in (1, 2))
    event_desc = (
        f"{pod} · Discharged from vessel (演示模拟已卸船)"
        if is_actual
        else f"Suez / En route to {pod} · Vessel departed transshipment port (演示模拟在途)"
    )

    return ContainerTrackResult(
        container_no=cno,
        is_leased=is_leased,
        inferred_carrier=carrier,
        resolved_carrier=resolved,
        query_status="demo",
        latest_eta=sim_dt.isoformat(),
        is_actual_arrival=is_actual,
        vessel_voyage=vessel,
        port_of_loading="Yantian / Ningbo, CN",
        port_of_discharge=pod,
        latest_event=event_desc,
        latest_event_time=today.isoformat() + " 09:30",
        source_provider="demo",
        official_links=build_official_tracking_links(cno, resolved),
    )
