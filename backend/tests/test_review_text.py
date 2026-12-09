"""Pure checks for scan-summary normalization (no database required)."""
from domain.review_text import normalize_summary


def test_duplicated_sentence_with_terminator_is_deduped_in_order():
    result = normalize_summary("日常巡查正常。消防通道堆物。消防通道堆物。已要求整改。")
    assert result.risk_lines == (
        "日常巡查正常", "消防通道堆物", "已要求整改",
    )
    assert result.duplicate_removed == 1
    assert result.risk_lines.index("消防通道堆物") == 1
    assert result.clean_summary == "日常巡查正常，消防通道堆物，已要求整改"


def test_duplicated_physical_line_is_deduped():
    text = "活动签到表（上午场）已核对归档。\n活动签到表（上午场）已核对归档。\n下午场回执齐全。"
    result = normalize_summary(text)
    assert result.source_line_count == 3
    assert result.duplicate_removed == 1
    assert result.risk_lines == (
        "活动签到表（上午场）已核对归档", "下午场回执齐全",
    )


def test_duplicated_clause_without_terminator_is_deduped():
    result = normalize_summary("报名名额已满，报名名额已满，候补名单另页登记。")
    assert result.risk_lines == ("报名名额已满", "候补名单另页登记")
    assert result.duplicate_removed == 1


def test_no_separator_verbatim_double_collapses():
    result = normalize_summary("消防通道堆物消防通道堆物")
    assert result.risk_lines == ("消防通道堆物",)
    assert result.doubled_collapsed is True
    assert result.duplicate_removed == 0


def test_space_separated_duplicate_keyword_group_dedups_by_unit():
    result = normalize_summary("活动预约 报名签到 名额确认 回执 活动预约 报名签到 名额确认 回执")
    assert result.risk_lines == ("活动预约", "报名签到", "名额确认", "回执")
    assert result.duplicate_removed == 4
    assert result.doubled_collapsed is False


def test_single_line_shorthand_card_is_kept_whole():
    result = normalize_summary("回执 归档 2019")
    assert result.single_line is True
    assert result.source_line_count == 1
    assert result.risk_lines == ("回执", "归档", "2019")
    assert result.duplicate_removed == 0


def test_short_permanent_card_survives_unchanged_content():
    text = "创馆章程 建馆决议 捐赠名录 原始档案"
    result = normalize_summary(text)
    assert result.single_line is True
    assert "创馆章程" in result.risk_lines
    assert result.clean_summary == text.replace(" ", "，")


def test_order_is_first_occurrence_even_with_repeats_spread_out():
    text = "甲风险。乙风险。甲风险。丙风险。乙风险。"
    result = normalize_summary(text)
    assert result.risk_lines == ("甲风险", "乙风险", "丙风险")


def test_full_width_and_whitespace_variants_compare_equal():
    result = normalize_summary("ＡＢＣ风险  排查。ABC风险 排查。")
    assert result.duplicate_removed >= 1
    assert len(result.risk_lines) == 2  # ＡＢＣ风险排查? NFKC folds ＡＢＣ -> ABC and spaces split


def test_empty_and_whitespace_text_is_safe():
    result = normalize_summary("   \n  ")
    assert result.risk_lines == ()
    assert result.clean_summary == ""
    assert result.single_line is False


def test_original_risk_order_is_never_sorted():
    # Risk order is source order: high-priority words appear after low ones in
    # the scan and must stay in that sequence after dedup.
    text = "低优先说明。火灾隐患。日常记录。消防通道堵塞。"
    result = normalize_summary(text)
    assert result.risk_lines == (
        "低优先说明", "火灾隐患", "日常记录", "消防通道堵塞",
    )
