"""Install the year-end review scenario: exactly 120 engineered box summaries.

The dataset mirrors the work order's conditions so the roster can be exercised
end to end against the real assessment pipeline:

* 88 boxes in the busy ``RV-EVENT`` series with long activity descriptions and
  scan artifacts (same sentence copied twice as inline repetition, duplicated
  physical lines, repeated clauses and a no-separator verbatim double);
* 8 short ``RV-FOUND`` permanent cards (one-line shorthand, one with a
  duplicated phrase) that must survive the length- and series-based filters;
* 14 ``RV-DEVICE`` maintenance boxes, one under an active box-specific hold;
* 10 ``RV-ARCH`` mixed shorthand/risk boxes, two of which are already on a
  signed handoff manifest (``RV-MF-2026-01``).

Natural keys make the script safe to re-run.

    DATABASE_URL=... python -m scripts.seed_review_scenario
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from core.bootstrap import migrate  # noqa: E402
from core.db import transaction  # noqa: E402
from domain.assessments import calculate  # noqa: E402
from domain.seed import seed as seed_demo_data  # noqa: E402

RV_SERIES = ("RV-EVENT", "RV-FOUND", "RV-DEVICE", "RV-ARCH")

EVENT_SENTENCES = [
    "活动预约：社区课堂报名签到，志愿者排班与场地申请回执一并归档。",
    "场次确认：报名名额核对，签到表与活动回执按场次装订。",
    "活动结束：场地复原检查，物资领用归还，志愿者签到记录留存。",
    "文体活动：合唱排练报名，场地申请审批，签到名册逐页登记。",
    "讲座场次：嘉宾回执、听众报名与座位安排清单归档。",
    "亲子活动：名额确认、安全告知书签、签到表和照片说明成册。",
]

# Global 1-based box numbers that carry each scan artifact.
DUP_INLINE = {3, 11, 42, 60, 77}
DUP_LINE = {5, 27, 33, 70}
DUP_CLAUSE = {19, 55}
DUP_DOUBLE = {1, 2, 33}  # 33 also gets a line artifact in practice; keep distinct below


def _event_description(index: int) -> tuple[str, str]:
    """Return (description, artifact_tag) for RV-{index:03d} in the event series."""
    parts = [EVENT_SENTENCES[(index + offset) % len(EVENT_SENTENCES)] for offset in range(2 + index % 3)]
    tag = "long_activity"

    if index in DUP_INLINE:
        repeated = "消防通道堆物，活动结束后必须清理。"
        parts.insert(1, repeated + repeated)
        tag = "dup_sentence_inline"
    elif index in DUP_LINE:
        line = "活动签到表（上午场）已核对归档。"
        body = "\n".join(parts)
        return f"{line}\n{line}\n{body}", "dup_sentence_line"
    elif index in DUP_CLAUSE:
        parts.insert(0, "报名名额已满，报名名额已满，候补名单另页登记。")
        tag = "dup_clause"
    elif index in DUP_DOUBLE and index in {1, 2}:
        phrase = "活动预约 报名签到 名额确认 回执"
        return f"{phrase} {phrase}", "dup_verbatim_double"

    text = "".join(parts)
    # A couple of deliberately long activity blurbs (still under the 800 char
    # column limit) to prove length does not buy seats.
    if index in {1, 2, 4, 8}:
        text = (text + EVENT_SENTENCES[index % len(EVENT_SENTENCES)] * 4)[:780]
        tag = "long_activity"
    return text[:800], tag


PERMANENT_CARDS = [
    "创馆章程 建馆决议 捐赠名录 原始档案",
    "创馆章程 街区口述 捐赠名录 原始档案",
    "建馆决议 历年馆志 原始档案 捐赠名录",
    "创馆章程 落成纪实 理事名册",
    "捐赠名录 理事名册 原始档案 建馆决议",
    "创馆章程 街区沿革 建馆决议 馆志",
    "章程原件 决议原件 捐赠清册 永久保存",
    "创馆章程 建馆决议 创馆章程 建馆决议 捐赠名录",
]

DEVICE_SENTENCES = [
    "设备维保：电梯季度巡检记录与工程验收报告成套归档。",
    "设备维保：配电交接试验单、保养协议与合同履约凭证留存。",
    "设备维保：消防设施年检报告、采购领用台账与质检报告装订。",
    "设备维保：锅炉返修追踪、保养协议续签与工程验收对照。",
]

ARCH_CARDS = [
    ("回执 归档 2019", "shorthand"),
    ("巡查记录 一层 西侧", "shorthand"),
    ("消防通道堆物 已下发整改通知", "risk_fire"),
    ("库房受潮 霉变点位 除湿记录", "risk_moisture"),
    ("门窗损坏 维修报价 验收单", "risk_damage"),
    ("档案借阅登记 归还核对 签字", "shorthand"),
    ("监控盲区 隐患整改 复查记录", "risk_security"),
    ("水浸告警 应急处置 转移清单", "risk_water"),
    ("年末综合摘要 待复核 第一批", "signed"),
    ("年末综合摘要 待复核 第二批", "signed"),
]


def scenario_specs() -> list[dict]:
    specs: list[dict] = []
    for index in range(1, 121):
        accession = f"RV-{index:03d}"
        seal = f"RV-SEAL-{index:03d}"
        shelf = f"西库三层 {(index - 1) // 10 + 1}架 {index:03d}位"
        if index <= 88:
            description, tag = _event_description(index)
            series = "RV-EVENT"
            closed_on = f"{2012 + index % 11}-{(index % 12) + 1:02d}-{(index % 27) + 1:02d}"
        elif index <= 96:
            description = PERMANENT_CARDS[index - 89]
            tag = "permanent_short_dup" if index == 96 else "permanent_short"
            series = "RV-FOUND"
            closed_on = f"{2001 + index % 9}-03-01"
        elif index <= 110:
            j = index - 97
            description = DEVICE_SENTENCES[j % len(DEVICE_SENTENCES)]
            if index == 105:
                repeated = "电梯巡检结论：运行正常。"
                description += repeated + repeated
                tag = "device_dup_sentence"
            else:
                tag = "device_maintenance"
            series = "RV-DEVICE"
            closed_on = f"{2015 + j % 7}-06-15"
        else:
            j = index - 111
            description, tag = ARCH_CARDS[j]
            series = "RV-ARCH"
            closed_on = f"{2018 + j % 6}-11-20"
        specs.append({
            "accession": accession,
            "series_code": series,
            "description": description,
            "closed_on": closed_on,
            "seal": seal,
            "shelf": shelf,
            "tag": tag,
        })
    return specs


def install_scenario(conn, *, assess: bool = True) -> dict:
    seed_demo_data(conn)  # verified training examples + base demo series/boxes
    conn.execute(
        "INSERT INTO record_series (code,title,custodian) VALUES "
        "('RV-EVENT','年末活动场次汇总','活动秘书组'),"
        "('RV-FOUND','建馆永久沿革卡片','理事秘书处'),"
        "('RV-DEVICE','设备维保与工程验收','后勤保障组'),"
        "('RV-ARCH','综合行政与安全巡查','馆务理事处') "
        "ON CONFLICT (code) DO NOTHING"
    )
    specs = scenario_specs()
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO archive_boxes "
            "(accession,series_code,description,closed_on,seal,shelf) "
            "VALUES (%(accession)s,%(series_code)s,%(description)s,%(closed_on)s,"
            "%(seal)s,%(shelf)s) ON CONFLICT (accession) DO NOTHING",
            specs,
        )

    # One active box-specific retention order on RV-110.
    conn.execute(
        "INSERT INTO retention_holds "
        "(hold_no,series_code,accession,reason,imposed_by) VALUES "
        "('RV-HOLD-001','RV-DEVICE','RV-110','年末专项复核：电梯巡检档案保留令','admin') "
        "ON CONFLICT (hold_no) DO NOTHING"
    )

    assessed = 0
    if assess:
        for spec in specs:
            exists = conn.execute(
                "SELECT 1 FROM catalog_assessments WHERE accession=%s LIMIT 1",
                (spec["accession"],),
            ).fetchone()
            if exists is None:
                calculate(conn, spec["accession"])
                assessed += 1

    # Signed handoff coverage for RV-119 / RV-120: proposal + manifest + lines.
    signed = []
    for accession in ("RV-119", "RV-120"):
        proposal = conn.execute(
            "SELECT id FROM disposition_proposals WHERE accession=%s AND withdrawn_at IS NULL",
            (accession,),
        ).fetchone()
        if proposal is None:
            assessment = conn.execute(
                "SELECT id FROM catalog_assessments WHERE accession=%s "
                "ORDER BY assessed_at DESC, id DESC LIMIT 1",
                (accession,),
            ).fetchone()
            if assessment is None:
                if assess:
                    calculate(conn, accession)
                    assessment = conn.execute(
                        "SELECT id FROM catalog_assessments WHERE accession=%s "
                        "ORDER BY assessed_at DESC, id DESC LIMIT 1",
                        (accession,),
                    ).fetchone()
                else:
                    raise RuntimeError(f"{accession} needs an assessment for the signed fixture")
            proposal_id = conn.execute(
                "INSERT INTO disposition_proposals "
                "(accession,assessment_id,chosen_category,review_note,proposed_by) "
                "VALUES (%s,%s,'short','年末综合摘要已核对，同意按短周期处置。','operator') "
                "RETURNING id",
                (accession, assessment["id"]),
            ).fetchone()["id"]
        else:
            proposal_id = proposal["id"]
        seal = conn.execute(
            "SELECT seal FROM archive_boxes WHERE accession=%s", (accession,)
        ).fetchone()["seal"]
        conn.execute(
            "INSERT INTO disposition_manifests "
            "(manifest_no,series_code,dispatch_ref,signed_by) VALUES "
            "('RV-MF-2026-01','RV-ARCH','北埠外运清点-RV-119-120','admin') "
            "ON CONFLICT (manifest_no) DO NOTHING"
        )
        conn.execute(
            "INSERT INTO disposition_manifest_lines "
            "(manifest_no,series_code,accession,proposal_id,seal) VALUES "
            "('RV-MF-2026-01','RV-ARCH',%s,%s,%s) ON CONFLICT (accession) DO NOTHING",
            (accession, proposal_id, seal),
        )
        signed.append(accession)

    counts = {
        "boxes": conn.execute("SELECT count(*) AS n FROM archive_boxes WHERE accession LIKE 'RV-%'").fetchone()["n"],
        "assessments": conn.execute("SELECT count(*) AS n FROM catalog_assessments WHERE accession LIKE 'RV-%'").fetchone()["n"],
        "signed": signed,
        "tags": {tag: sum(1 for spec in specs if spec["tag"] == tag) for tag in sorted({s["tag"] for s in specs})},
    }
    return counts


def main() -> int:
    migrate()
    started = time.perf_counter()
    with transaction() as conn:
        counts = install_scenario(conn)
    print(json.dumps({"installed_in_ms": int((time.perf_counter() - started) * 1000), **counts},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
