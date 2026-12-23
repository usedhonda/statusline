"""Tests for statusline.py — unit tests + smoke tests."""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch, MagicMock

# Add project root to path so we can import statusline
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Disable colors for deterministic test output
os.environ["NO_COLOR"] = "1"

import statusline


# ============================================
# Unit Tests — pure function input/output
# ============================================


class TestFormatTokenCount:
    def test_millions(self):
        assert statusline.format_token_count(1500000) == "1.5M"

    def test_thousands(self):
        assert statusline.format_token_count(1000) == "1.0K"
        assert statusline.format_token_count(45000) == "45.0K"

    def test_below_thousand(self):
        assert statusline.format_token_count(500) == "500"
        assert statusline.format_token_count(0) == "0"


class TestFormatTokenCountShort:
    def test_large_millions(self):
        assert statusline.format_token_count_short(200000000) == "200M"

    def test_small_millions(self):
        assert statusline.format_token_count_short(14000000) == "14.0M"
        assert statusline.format_token_count_short(1500000) == "1.5M"

    def test_large_thousands(self):
        assert statusline.format_token_count_short(332000) == "332K"
        assert statusline.format_token_count_short(500000) == "500K"

    def test_small_thousands(self):
        assert statusline.format_token_count_short(14000) == "14.0K"
        assert statusline.format_token_count_short(99500) == "99.5K"

    def test_below_thousand(self):
        assert statusline.format_token_count_short(999) == "999"
        assert statusline.format_token_count_short(0) == "0"


class TestShortenModelName:
    def test_normal_mode(self):
        assert statusline.shorten_model_name("Claude Opus 4.6") == "Opus 4.6"
        assert statusline.shorten_model_name("Claude Sonnet 4") == "Sonnet 4"

    def test_context_suffix_stripped(self):
        assert statusline.shorten_model_name("Claude Sonnet 4.6 (1M context)") == "Sonnet 4.6"
        assert statusline.shorten_model_name("Sonnet 4.6 (200k context)") == "Sonnet 4.6"

    def test_version_before_family(self):
        assert statusline.shorten_model_name("Claude 3.5 Sonnet") == "Sonnet 3.5"
        assert statusline.shorten_model_name("3.5 Haiku") == "Haiku 3.5"

    def test_tight_mode(self):
        assert statusline.shorten_model_name("Claude Opus 4.6", tight=True) == "Op4.6"
        assert statusline.shorten_model_name("Claude Sonnet 4", tight=True) == "Son4"
        assert statusline.shorten_model_name("Claude 3.5 Haiku", tight=True) == "Hai3.5"
        assert statusline.shorten_model_name("Claude Sonnet 4.6 (1M context)", tight=True) == "Son4.6"

    def test_fable(self):
        assert statusline.shorten_model_name("Fable 5 (1M context)") == "Fable 5"
        assert statusline.shorten_model_name("Claude Fable 5") == "Fable 5"
        assert statusline.shorten_model_name("Fable 5 (1M context)", tight=True) == "Fab5"
        assert statusline.shorten_model_name("Claude Fable 5", tight=True) == "Fab5"

    def test_raw_model_id(self):
        # Some CC versions pass the raw model id as display_name.
        assert statusline.shorten_model_name("claude-fable-5[1m]") == "Fable 5"
        assert statusline.shorten_model_name("claude-fable-5") == "Fable 5"
        assert statusline.shorten_model_name("claude-opus-4-7[1m]") == "Opus 4.7"
        assert statusline.shorten_model_name("claude-sonnet-4-6") == "Sonnet 4.6"
        assert statusline.shorten_model_name("claude-haiku-4-5-20251001") == "Haiku 4.5"
        assert statusline.shorten_model_name("claude-fable-5[1m]", tight=True) == "Fab5"
        assert statusline.shorten_model_name("claude-opus-4-7[1m]", tight=True) == "Op4.7"


class TestTruncateText:
    def test_short_text(self):
        assert statusline.truncate_text("hello", 10) == "hello"

    def test_exact_length(self):
        assert statusline.truncate_text("hello", 5) == "hello"

    def test_long_text(self):
        assert statusline.truncate_text("hello world", 8) == "hello..."

    def test_max_len_3_or_less(self):
        assert statusline.truncate_text("hello", 3) == "hel"
        assert statusline.truncate_text("hello", 1) == "h"


class TestGetDisplayMode:
    def test_full(self):
        assert statusline.get_display_mode(68) == "full"
        assert statusline.get_display_mode(120) == "full"
        assert statusline.get_display_mode(60) == "full"

    def test_compact(self):
        assert statusline.get_display_mode(35) == "compact"
        assert statusline.get_display_mode(59) == "compact"

    def test_tight(self):
        assert statusline.get_display_mode(34) == "tight"
        assert statusline.get_display_mode(10) == "tight"


class TestGetDisplayWidth:
    def test_ascii(self):
        assert statusline.get_display_width("hello") == 5

    def test_cjk(self):
        # CJK characters are width 2
        assert statusline.get_display_width("\u6d4b\u8bd5") == 4  # two CJK chars

    def test_ansi_ignored(self):
        assert statusline.get_display_width("\033[1;91mhello\033[0m") == 5

    def test_empty(self):
        assert statusline.get_display_width("") == 0


class TestStripAnsi:
    def test_strips_color(self):
        assert statusline.strip_ansi("\033[1;91mred\033[0m") == "red"

    def test_no_ansi(self):
        assert statusline.strip_ansi("plain") == "plain"

    def test_multiple_codes(self):
        assert statusline.strip_ansi("\033[1m\033[91mbold red\033[0m") == "bold red"


class TestGetProgressBar:
    def test_zero_percent(self):
        bar = statusline.get_progress_bar(0, width=10)
        clean = statusline.strip_ansi(bar)
        assert len(clean) == 10
        assert clean.count("█") == 0

    def test_fifty_percent(self):
        bar = statusline.get_progress_bar(50, width=10)
        clean = statusline.strip_ansi(bar)
        assert clean.count("█") == 5

    def test_hundred_percent(self):
        bar = statusline.get_progress_bar(100, width=10)
        clean = statusline.strip_ansi(bar)
        assert clean.count("█") == 10

    def test_fraction_segment(self):
        # 49% of 20 = 9.8 -> 9 filled + 1 dim + 10 empty = 20
        bar = statusline.get_progress_bar(49, width=20)
        clean = statusline.strip_ansi(bar)
        assert len(clean) == 20
        assert clean.count("█") == 10  # 9 bright + 1 dim
        assert clean.count("▒") == 10

    def test_no_fraction_at_zero(self):
        bar = statusline.get_progress_bar(0, width=20)
        clean = statusline.strip_ansi(bar)
        assert clean.count("█") == 0
        assert clean.count("▒") == 20

    def test_no_fraction_at_hundred(self):
        bar = statusline.get_progress_bar(100, width=20)
        clean = statusline.strip_ansi(bar)
        assert clean.count("█") == 20
        assert clean.count("▒") == 0

    def test_fraction_uses_dim_color(self):
        """Verify fractional segment uses dim color when colors are enabled"""
        import os
        saved = os.environ.pop('NO_COLOR', None)
        try:
            bar = statusline.get_progress_bar(49, width=20)
            assert '\033[32m' in bar  # DIM_GREEN (non-bold)
        finally:
            if saved is not None:
                os.environ['NO_COLOR'] = saved

    def test_total_width_consistent(self):
        for pct in [0, 10, 25, 33, 49, 50, 75, 80, 90, 99, 100]:
            bar = statusline.get_progress_bar(pct, width=20)
            clean = statusline.strip_ansi(bar)
            assert len(clean) == 20, f"Width mismatch at {pct}%: got {len(clean)}"


class TestCreateSparkline:
    def test_empty(self):
        assert statusline.create_sparkline([]) == ""

    def test_all_zeros(self):
        result = statusline.create_sparkline([0, 0, 0], width=3)
        clean = statusline.strip_ansi(result)
        assert len(clean) == 3

    def test_all_same_nonzero(self):
        result = statusline.create_sparkline([5, 5, 5], width=3)
        clean = statusline.strip_ansi(result)
        assert len(clean) == 3

    def test_varying_values(self):
        result = statusline.create_sparkline([1, 5, 10], width=3)
        clean = statusline.strip_ansi(result)
        assert len(clean) == 3

    def test_future_style_bar_uses_bar_char(self):
        """future_style='bar' renders future segments as ▁ in DARK_GRAY."""
        result = statusline.create_sparkline([10, 20, 30, 40, 50], width=5, current_pos=0.4, future_style="bar")
        clean = statusline.strip_ansi(result)
        assert len(clean) == 5
        # Future segments should be ▁ (the lowest bar char)
        assert "▁" in clean
        # Should use DARK_GRAY color for future segments
        assert statusline.Colors.DARK_GRAY in result

    def test_future_style_block_uses_underbar(self):
        """future_style='block' (default) renders future segments as ▁ in FUTURE_GRAY."""
        result = statusline.create_sparkline([10, 20, 30, 40, 50], width=5, current_pos=0.4, future_style="block")
        clean = statusline.strip_ansi(result)
        assert len(clean) == 5
        # Future segments use ▁ (chars[0]) with FUTURE_GRAY, not ▒
        assert "▒" not in clean
        assert statusline.Colors.FUTURE_GRAY in result

    def test_future_style_bar_equal_values(self):
        """future_style='bar' works with equal (non-zero) values."""
        result = statusline.create_sparkline([5, 5, 5, 5], width=4, current_pos=0.25, future_style="bar")
        clean = statusline.strip_ansi(result)
        assert len(clean) == 4
        assert statusline.Colors.FUTURE_GRAY in result


class TestGetPercentageColor:
    def test_green_below_80(self):
        result = statusline.get_percentage_color(79)
        assert result == statusline.Colors.BRIGHT_GREEN

    def test_yellow_at_80(self):
        result = statusline.get_percentage_color(80)
        assert result == statusline.Colors.BRIGHT_YELLOW

    def test_yellow_at_89(self):
        result = statusline.get_percentage_color(89)
        assert result == statusline.Colors.BRIGHT_YELLOW

    def test_red_at_90(self):
        result = statusline.get_percentage_color(90)
        assert result == "\033[1;91m"


class TestGetPercentageColorDim:
    def test_dim_green_below_80(self):
        result = statusline.get_percentage_color_dim(79)
        assert result == statusline.Colors.DIM_GREEN

    def test_dim_yellow_at_80(self):
        result = statusline.get_percentage_color_dim(80)
        assert result == statusline.Colors.DIM_YELLOW

    def test_dim_red_at_90(self):
        result = statusline.get_percentage_color_dim(90)
        assert result == statusline.Colors.DIM_RED

    def test_dim_differs_from_bright_with_color(self):
        """Verify dim colors differ from bright when colors are enabled"""
        import os
        saved = os.environ.pop('NO_COLOR', None)
        try:
            assert statusline.get_percentage_color_dim(50) != statusline.get_percentage_color(50)
        finally:
            if saved is not None:
                os.environ['NO_COLOR'] = saved


class TestFormatCost:
    def test_very_small(self):
        assert statusline.format_cost(0.003) == "$0.0030"

    def test_under_one(self):
        assert statusline.format_cost(0.03) == "$0.030"
        assert statusline.format_cost(0.5) == "$0.500"

    def test_over_one(self):
        assert statusline.format_cost(1.50) == "$1.50"
        assert statusline.format_cost(12.34) == "$12.34"


class TestCalculateCost:
    def test_opus_pricing(self):
        cost = statusline.calculate_cost(
            input_tokens=1000000, output_tokens=100000,
            cache_creation=0, cache_read=0,
            model_name="Opus 4"
        )
        # Input: 1M * $15/M = $15, Output: 0.1M * $75/M = $7.5
        expected = 15.0 + 7.5
        assert abs(cost - expected) < 0.001

    def test_sonnet_pricing(self):
        cost = statusline.calculate_cost(
            input_tokens=1000000, output_tokens=100000,
            cache_creation=0, cache_read=0,
            model_name="Sonnet 4"
        )
        # Input: 1M * $3/M = $3, Output: 0.1M * $15/M = $1.5
        expected = 3.0 + 1.5
        assert abs(cost - expected) < 0.001

    def test_haiku_pricing(self):
        cost = statusline.calculate_cost(
            input_tokens=1000000, output_tokens=100000,
            cache_creation=0, cache_read=0,
            model_name="Haiku"
        )
        # Input: 1M * $1/M = $1, Output: 0.1M * $5/M = $0.5
        expected = 1.0 + 0.5
        assert abs(cost - expected) < 0.001

    def test_cache_tokens(self):
        cost = statusline.calculate_cost(
            input_tokens=0, output_tokens=0,
            cache_creation=1000000, cache_read=1000000,
            model_name="Opus 4"
        )
        # Cache write: 1M * $18.75/M, Cache read: 1M * $1.50/M
        expected = 18.75 + 1.50
        assert abs(cost - expected) < 0.001

    def test_model_id_detection(self):
        cost = statusline.calculate_cost(
            input_tokens=1000000, output_tokens=0,
            cache_creation=0, cache_read=0,
            model_name="Unknown", model_id="claude-sonnet-4-6"
        )
        # Should detect "sonnet" in model_id
        assert abs(cost - 3.0) < 0.001

    # --- Versioned pricing (Anthropic 2026 pricing snapshot) ---

    def test_opus_4_7_pricing(self):
        cost = statusline.calculate_cost(
            input_tokens=1_000_000, output_tokens=100_000,
            cache_creation=0, cache_read=0,
            model_name="Claude Opus 4.7", model_id="claude-opus-4-7",
        )
        # Opus 4.7: $5 input + 0.1M * $25 = $5 + $2.5
        assert abs(cost - 7.5) < 0.001

    def test_fable_5_pricing(self):
        cost = statusline.calculate_cost(
            input_tokens=1_000_000, output_tokens=100_000,
            cache_creation=0, cache_read=0,
            model_name="Fable 5 (1M context)", model_id="claude-fable-5",
        )
        # Fable 5: $10 input + 0.1M * $50 = $10 + $5
        assert abs(cost - 15.0) < 0.001

    def test_opus_4_8_uses_new_tier_not_legacy(self):
        # Regression: "opus-4-8" must not be caught by the legacy "opus-4" match ($15/$75).
        cost = statusline.calculate_cost(
            input_tokens=1_000_000, output_tokens=100_000,
            cache_creation=0, cache_read=0,
            model_name="Claude Opus 4.8", model_id="claude-opus-4-8",
        )
        # Opus 4.8: $5 input + 0.1M * $25 = $5 + $2.5
        assert abs(cost - 7.5) < 0.001

    def test_opus_4_6_pricing_same_as_4_7(self):
        cost = statusline.calculate_cost(
            input_tokens=1_000_000, output_tokens=0,
            cache_creation=0, cache_read=0,
            model_name="Claude Opus 4.6", model_id="claude-opus-4-6",
        )
        assert abs(cost - 5.0) < 0.001

    def test_opus_4_5_pricing_same_as_4_7(self):
        cost = statusline.calculate_cost(
            input_tokens=1_000_000, output_tokens=0,
            cache_creation=0, cache_read=0,
            model_name="Claude Opus 4.5", model_id="claude-opus-4-5",
        )
        assert abs(cost - 5.0) < 0.001

    def test_opus_4_1_keeps_legacy_pricing(self):
        cost = statusline.calculate_cost(
            input_tokens=1_000_000, output_tokens=100_000,
            cache_creation=0, cache_read=0,
            model_name="Claude Opus 4.1", model_id="claude-opus-4-1",
        )
        # Opus 4.1: $15 + 0.1M * $75 = $22.5
        assert abs(cost - 22.5) < 0.001

    def test_sonnet_4_6_pricing(self):
        cost = statusline.calculate_cost(
            input_tokens=1_000_000, output_tokens=100_000,
            cache_creation=0, cache_read=0,
            model_name="Claude Sonnet 4.6", model_id="claude-sonnet-4-6",
        )
        # Sonnet 4.6: $3 + 0.1M * $15 = $4.5
        assert abs(cost - 4.5) < 0.001

    def test_sonnet_5_5_cache_read_special_rate(self):
        # Anthropic reduced Sonnet 5.5 cache reads to $0.10/MTok in October 2026.
        for name, model_id in [
            ("Claude Sonnet 5.5", "claude-sonnet-5-5"),
            ("Unknown", "claude-sonnet-5-5"),
            ("Claude Sonnet 5.5", ""),
        ]:
            cost = statusline.calculate_cost(
                input_tokens=0, output_tokens=0,
                cache_creation=0, cache_read=1_000_000,
                model_name=name, model_id=model_id,
            )
            assert abs(cost - 0.10) < 0.001

    def test_sonnet_5_cache_read_retains_standard_multiplier(self):
        # Only Sonnet 5.5 gets the discounted cache-read rate.
        cost = statusline.calculate_cost(
            input_tokens=0, output_tokens=0,
            cache_creation=0, cache_read=1_000_000,
            model_name="Claude Sonnet 5", model_id="claude-sonnet-5",
        )
        assert abs(cost - 0.20) < 0.001

    def test_haiku_5_5_prompt_tiers(self):
        # The threshold includes cache reads/writes, but excludes output.
        # All token classes switch together immediately above 100,000 input.
        for name, model_id in [
            ('Claude Haiku 5.5', ''),
            ('Unknown', 'claude-haiku-5-5'),
            ('Claude Haiku 5.5', 'claude-haiku-5-5'),
        ]:
            for fresh, expected in [(1, 0.0714999), (2, 0.3575)]:
                cost = statusline.calculate_cost(
                    fresh, 125000, 999999, 50000, name, model_id,
                    cache_creation_5m=20000, cache_creation_1h=29999,
                    prompt_tokens=fresh + 20000 + 29999 + 50000,
                )
                assert abs(cost - expected) < 1e-10, (name, model_id, fresh, cost)

    def test_haiku_5_5_unknown_prompt_uses_conservative_tier(self):
        # An aggregate must not be mistaken for one small prompt.
        cost = statusline.calculate_cost(
            10000, 10000, 20000, 30000, model_id='claude-haiku-5-5',
        )
        assert abs(cost - 0.044) < 1e-10

    def test_request_prompt_tokens_requires_complete_single_request(self):
        usage = {'input_tokens': 1, 'output_tokens': 50000,
                 'cache_creation_input_tokens': 49999, 'cache_read_input_tokens': 50000}
        assert statusline._request_prompt_tokens(usage) == 100000
        assert statusline._request_prompt_tokens(dict(usage, iterations=[{'type': 'message'}])) == 100000
        assert statusline._request_prompt_tokens(dict(usage, iterations=[
            {'type': 'message'}, {'type': 'message'},
        ])) is None
        del usage['cache_read_input_tokens']
        assert statusline._request_prompt_tokens(usage) is None
        assert statusline._request_prompt_tokens({}) is None

    def test_haiku_4_5_pricing(self):
        cost = statusline.calculate_cost(
            input_tokens=1_000_000, output_tokens=100_000,
            cache_creation=0, cache_read=0,
            model_name="Claude Haiku 4.5", model_id="claude-haiku-4-5",
        )
        # Haiku 4.5: $1 + 0.1M * $5 = $1.5
        assert abs(cost - 1.5) < 0.001

    def test_haiku_3_5_legacy_pricing(self):
        cost = statusline.calculate_cost(
            input_tokens=1_000_000, output_tokens=100_000,
            cache_creation=0, cache_read=0,
            model_name="Claude Haiku 3.5", model_id="claude-haiku-3-5",
        )
        # Haiku 3.5: $0.80 + 0.1M * $4 = $1.20
        assert abs(cost - 1.20) < 0.001

    def test_unknown_model_falls_back_to_opus_47_tier(self):
        cost = statusline.calculate_cost(
            input_tokens=1_000_000, output_tokens=0,
            cache_creation=0, cache_read=0,
            model_name="Made-Up Model", model_id="claude-future-99",
        )
        # Default to current flagship Opus pricing ($5 input).
        assert abs(cost - 5.0) < 0.001

    def test_split_1h_5m_cache_pricing(self):
        # Opus 4.7: input $5; 5m write = $6.25, 1h write = $10, read = $0.50.
        cost = statusline.calculate_cost(
            input_tokens=0, output_tokens=0, cache_creation=0, cache_read=0,
            model_name="Claude Opus 4.7", model_id="claude-opus-4-7",
            cache_creation_5m=1_000_000, cache_creation_1h=1_000_000,
        )
        # 1M * $6.25 + 1M * $10 = $16.25
        assert abs(cost - 16.25) < 0.001

    def test_legacy_cache_path_treated_as_5m(self):
        # Old callers pass `cache_creation` only — must be billed as 5m write.
        cost = statusline.calculate_cost(
            input_tokens=0, output_tokens=0,
            cache_creation=1_000_000, cache_read=0,
            model_name="Claude Opus 4.7", model_id="claude-opus-4-7",
        )
        # 1M * $6.25 = $6.25
        assert abs(cost - 6.25) < 0.001


class TestFixtureParsing:
    """Smoke test against the bundled Claude Code 2.1.x transcript fixture."""

    FIXTURE_PATH = Path(__file__).parent / 'fixtures' / 'transcript_cc_2_1_x.jsonl'

    def test_fixture_parses_cleanly(self):
        with open(self.FIXTURE_PATH, encoding='utf-8') as f:
            entries = [json.loads(line) for line in f if line.strip()]
        # Must contain the new entry kinds Claude Code 2.1.x emits.
        types = {e.get('type') for e in entries}
        assert {'last-prompt', 'permission-mode', 'file-history-snapshot',
                'ai-title', 'user', 'assistant'} <= types

    def test_fixture_assistant_usage_extracts_correctly(self):
        with open(self.FIXTURE_PATH, encoding='utf-8') as f:
            entries = [json.loads(line) for line in f if line.strip()]
        assistants = [e for e in entries if e.get('type') == 'assistant']
        assert len(assistants) == 2

        # First assistant: 1h-only cache (1024 of 1h, 0 of 5m).
        u1 = assistants[0]['message']['usage']
        total1, c5_1, c1_1, cr1 = statusline.extract_cache_breakdown(u1)
        assert (total1, c5_1, c1_1, cr1) == (1024, 0, 1024, 2048)

        # Second assistant: 5m-only cache (512 of 5m, 0 of 1h).
        u2 = assistants[1]['message']['usage']
        total2, c5_2, c1_2, cr2 = statusline.extract_cache_breakdown(u2)
        assert (total2, c5_2, c1_2, cr2) == (512, 512, 0, 4096)

    def test_fixture_total_cost_with_split_pricing(self):
        with open(self.FIXTURE_PATH, encoding='utf-8') as f:
            entries = [json.loads(line) for line in f if line.strip()]
        assistants = [e for e in entries if e.get('type') == 'assistant']
        model_id = assistants[0]['message']['model']  # claude-opus-4-7

        total = 0.0
        for a in assistants:
            u = a['message']['usage']
            _, c5, c1, cr = statusline.extract_cache_breakdown(u)
            total += statusline.calculate_cost(
                input_tokens=u.get('input_tokens', 0),
                output_tokens=u.get('output_tokens', 0),
                cache_creation=0,
                cache_read=cr,
                model_name='', model_id=model_id,
                cache_creation_5m=c5, cache_creation_1h=c1,
            )
        # Opus 4.7: input $5, output $25, 5m $6.25, 1h $10, read $0.50 (per MTok).
        # Msg1: 12*5 + 48*25 + 0*6.25 + 1024*10 + 2048*0.5  = 60 + 1200 + 0 + 10240 + 1024  = 12524
        # Msg2:  6*5 + 24*25 + 512*6.25 + 0*10 + 4096*0.5    = 30 + 600 + 3200 + 0 + 2048   = 5878
        # Sum (in micro-USD)                                                              = 18402
        expected = 18_402 / 1_000_000
        assert abs(total - expected) < 1e-6, f'got {total} expected {expected}'


class TestExtractCacheBreakdown:
    """5m vs 1h cache token split for usage dicts."""

    def test_modern_usage_with_dict_breakdown(self):
        usage = {
            'cache_creation': {
                'ephemeral_5m_input_tokens': 100,
                'ephemeral_1h_input_tokens': 900,
            },
            'cache_creation_input_tokens': 1000,
            'cache_read_input_tokens': 250,
        }
        total, c5, c1, cr = statusline.extract_cache_breakdown(usage)
        assert (total, c5, c1, cr) == (1000, 100, 900, 250)

    def test_legacy_usage_flat_sum_treated_as_5m(self):
        usage = {
            'cache_creation_input_tokens': 500,
            'cache_read_input_tokens': 0,
        }
        total, c5, c1, cr = statusline.extract_cache_breakdown(usage)
        assert (total, c5, c1, cr) == (500, 500, 0, 0)

    def test_missing_usage_returns_zeros(self):
        assert statusline.extract_cache_breakdown({}) == (0, 0, 0, 0)
        assert statusline.extract_cache_breakdown(None) == (0, 0, 0, 0)

    def test_dict_with_null_values_safe(self):
        usage = {
            'cache_creation': {
                'ephemeral_5m_input_tokens': None,
                'ephemeral_1h_input_tokens': None,
            },
            'cache_read_input_tokens': None,
        }
        assert statusline.extract_cache_breakdown(usage) == (0, 0, 0, 0)


class TestReducedContextBadge:
    """(200K) badge: 1M is the default now, so only a model running below it is marked."""

    def test_default_1m_models_show_no_badge(self):
        # New families must not need a whitelist entry to stay quiet.
        for model in ("Opus 5.5", "claude-opus-5-5[1m]", "Sonnet 5", "Fable 5.1", "Some Future Model"):
            assert statusline.should_show_reduced_context_badge(model, 1_000_000) is False

    def test_1m_capable_model_at_200k_shows_badge(self):
        # A 4.6 model without [1m], or CLAUDE_CODE_DISABLE_1M_CONTEXT.
        assert statusline.should_show_reduced_context_badge("Opus 4.6", 200_000) is True
        assert statusline.should_show_reduced_context_badge("Opus 5.5", 200_000) is True

    def test_haiku_is_200k_by_design(self):
        assert statusline.should_show_reduced_context_badge("Haiku 4.5", 200_000) is False
        assert statusline.should_show_reduced_context_badge("x claude-haiku-4-5", 200_000) is False

    def test_missing_context_size_is_not_read_as_200k(self):
        assert statusline.should_show_reduced_context_badge("Opus 5.5", None) is False
        assert statusline.should_show_reduced_context_badge(None, None) is False


class TestLine1Badges:
    """effort / fast mode / PR / prompt cache come straight from Claude Code stdin."""

    @staticmethod
    def _plain(text):
        return re.sub(r'\x1b\[[0-9;]*m', '', text)

    def test_model_badge_carries_effort_and_fast_mode(self):
        ctx = {'model': 'Opus 5.5', 'effort': 'medium', 'fast_mode': True, 'reported_context_size': 1_000_000}
        assert self._plain(statusline.format_model_badge(ctx, tight=True)) == "[Op5.5·med⚡]"

    def test_model_modifiers_are_colored_apart_from_the_model_name(self):
        ctx = {'model': 'Opus 5.5', 'effort': 'medium', 'reported_context_size': 1_000_000}
        badge = statusline.format_model_badge(ctx, tight=True)
        assert f"Op5.5{statusline.Colors.BRIGHT_MAGENTA}·med" in badge

    def test_model_badge_without_optional_fields(self):
        ctx = {'model': 'Opus 5.5', 'reported_context_size': 1_000_000}
        assert self._plain(statusline.format_model_badge(ctx)) == "[Opus 5.5]"

    def test_model_badge_marks_reduced_context(self):
        ctx = {'model': 'Opus 4.6', 'effort': 'xhigh', 'reported_context_size': 200_000}
        assert self._plain(statusline.format_model_badge(ctx, tight=True)) == "[Op4.6·xh(200K)]"

    def test_pr_badge(self):
        assert self._plain(statusline.format_pr_badge({'number': 17, 'review_state': 'approved'})) == "#17✓"
        assert self._plain(statusline.format_pr_badge({'number': 17, 'review_state': 'changes_requested'})) == "#17✗"
        assert self._plain(statusline.format_pr_badge({'number': 17, 'review_state': 'draft'})) == "#17✎"
        assert self._plain(statusline.format_pr_badge({'number': 17})) == "#17"
        assert statusline.format_pr_badge(None) == ""

    def test_cache_badge_shows_when_it_goes_cold_then_goes_cold(self):
        now = 1_000_000.0
        expires_at = now + 41 * 60 + 5
        warm = {'warm': True, 'caching_observed': True, 'expires_at': expires_at}
        cold_at = time.strftime('%H:%M', time.localtime(expires_at))
        assert self._plain(statusline.format_cache_badge(warm, now=now)) == f"🔥{cold_at}"
        cold = {'warm': False, 'caching_observed': True, 'expires_at': None}
        assert self._plain(statusline.format_cache_badge(cold, now=now)) == "❄"
        assert statusline.format_cache_badge(None, now=now) == ""
        assert statusline.format_cache_badge({'warm': False, 'caching_observed': False}, now=now) == ""


class TestFable52Pricing:
    """Anthropic Nov 9, 2026 Fable 5.2 rates, including special cache and fast mode."""

    def test_standard_input_output_both_name_and_model_id(self):
        for model_name, model_id in [
            ("Claude Fable 5.2", ""),
            ("Unknown", "claude-fable-5-2"),
            ("Fable 5.2 (1M context)", "claude-fable-5-2"),
        ]:
            assert statusline._resolve_model_rates(model_name, model_id) == (8.00, 40.00)
            assert statusline.calculate_cost(
                1_000_000, 1_000_000, 0, 0,
                model_name=model_name, model_id=model_id,
            ) == 48.00

    def test_cache_reads_and_writes(self):
        assert statusline.calculate_cost(
            0, 0, 0, 1_000_000, model_id="claude-fable-5-2",
        ) == 0.20
        assert statusline.calculate_cost(
            0, 0, 0, 0, model_id="claude-fable-5-2",
            cache_creation_5m=1_000_000, cache_creation_1h=1_000_000,
        ) == 26.00  # 5m $10 + 1h $16

    def test_fast_mode_doubles_all_rates(self):
        assert statusline.calculate_cost(
            1_000_000, 1_000_000, 0, 1_000_000,
            model_id="claude-fable-5-2", fast=True,
        ) == 96.40  # ($8 + $40 + $0.20) * 2

    def test_previous_fable_versions_not_repriced(self):
        assert statusline._resolve_model_rates("Fable 5.1", "") == (10.00, 50.00)
        assert statusline._resolve_model_rates("Fable 5", "") == (10.00, 50.00)
        assert statusline.calculate_cost(0, 0, 0, 1_000_000, model_id="claude-fable-5-1") == 0.25
        assert statusline.calculate_cost(0, 0, 0, 1_000_000, model_id="claude-fable-5") == 1.00


class TestFable51CacheReadRate:
    """Fable 5.1 reads cache at $0.25/MTok, not 0.10x of its $10 input."""

    def test_fable_5_1_cache_read_rate(self):
        cost = statusline.calculate_cost(0, 0, 0, 1_000_000, model_name="claude-fable-5-1")
        assert abs(cost - 0.25) < 1e-9

    def test_fable_5_keeps_the_flat_multiplier(self):
        cost = statusline.calculate_cost(0, 0, 0, 1_000_000, model_name="claude-fable-5")
        assert abs(cost - 1.00) < 1e-9


class TestOpus55Pricing:
    """Opus 5.5: $4 input, $20 output, cache reads $0.20 per MTok."""

    def test_input_and_output(self):
        assert statusline._resolve_model_rates("Opus 5.5", "claude-opus-5-5") == (4.00, 20.00)
        cost = statusline.calculate_cost(1_000_000, 1_000_000, 0, 0, model_name="claude-opus-5-5")
        assert abs(cost - 24.00) < 1e-9

    def test_cache_read(self):
        cost = statusline.calculate_cost(0, 0, 0, 1_000_000, model_name="claude-opus-5-5")
        assert abs(cost - 0.20) < 1e-9

    def test_opus_5_unchanged(self):
        assert statusline._resolve_model_rates("Opus 5", "claude-opus-5") == (5.00, 25.00)


class TestClaude56Pricing:
    """Official Dec 21, 2026 pricing; retain distinct older model tiers."""

    def test_opus_56_standard_and_cache(self):
        for name, model_id in (
            ("Opus 5.6", ""),
            ("Unknown", "claude-opus-5-6"),
            ("Unknown", "claude-opus-5-6[1m]"),
        ):
            assert statusline._resolve_model_rates(name, model_id) == (4.00, 20.00)
            assert abs(statusline.calculate_cost(
                1_000_000, 1_000_000, 0, 1_000_000,
                model_name=name, model_id=model_id,
                cache_creation_5m=1_000_000, cache_creation_1h=1_000_000,
            ) - 37.20) < 1e-9

    def test_opus_56_fast_when_reported(self):
        # Only applicable where the provider offers fast mode.
        assert abs(statusline.calculate_cost(
            1_000_000, 1_000_000, 0, 1_000_000,
            model_id="claude-opus-5-6", fast=True,
        ) - 48.40) < 1e-9

    def test_sonnet_56_standard_and_cache(self):
        for name, model_id in (
            ("Sonnet 5.6", ""),
            ("Unknown", "claude-sonnet-5-6"),
        ):
            assert statusline._resolve_model_rates(name, model_id) == (2.00, 10.00)
            assert abs(statusline.calculate_cost(
                1_000_000, 1_000_000, 0, 1_000_000,
                model_name=name, model_id=model_id,
                cache_creation_5m=1_000_000, cache_creation_1h=1_000_000,
            ) - 18.60) < 1e-9


class TestSonnet5Pricing:
    def test_sonnet_5(self):
        assert statusline._resolve_model_rates("Sonnet 5", "claude-sonnet-5") == (2.00, 10.00)

    def test_sonnet_4_x_unchanged(self):
        assert statusline._resolve_model_rates("Sonnet 4.5", "claude-sonnet-4-5") == (3.00, 15.00)
        assert statusline._resolve_model_rates("Sonnet 4.6", "claude-sonnet-4-6") == (3.00, 15.00)


# ============================================
# Smoke Tests — subprocess end-to-end
# ============================================

STATUSLINE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "statusline.py"
)


def _run_statusline(input_data, *args, env=None, timeout=10):
    """Use the isolated test environment for every CLI smoke/performance run."""
    return subprocess.run(
        [sys.executable, STATUSLINE_PATH, *args],
        input=input_data, capture_output=True, text=True, timeout=timeout,
        env={**os.environ, **(env or {})},
    )


class TestDoSetup:
    """Setup selects this installation even during migration from pip/brew."""

    def _run_setup(self, tmp_path, ccsl_on_path):
        settings = tmp_path / '.claude' / 'settings.json'
        with patch.object(statusline.Path, 'home', return_value=tmp_path), \
             patch.object(statusline.shutil, 'which',
                          return_value='/usr/local/bin/ccsl' if ccsl_on_path else None):
            statusline.do_setup()
        return json.loads(settings.read_text())['statusLine']['command']

    def test_uses_current_install_when_retired_ccsl_is_on_path(self, tmp_path):
        import shlex
        argv = [sys.executable, STATUSLINE_PATH]
        expected = subprocess.list2cmdline(argv) if os.name == 'nt' else shlex.join(argv)
        assert self._run_setup(tmp_path, ccsl_on_path=True) == expected

    def test_uses_current_python_without_ccsl_on_path(self, tmp_path):
        import shlex
        argv = [sys.executable, STATUSLINE_PATH]
        expected = subprocess.list2cmdline(argv) if os.name == 'nt' else shlex.join(argv)
        assert self._run_setup(tmp_path, ccsl_on_path=False) == expected


class TestWatchSchemaDrift:
    """CC バージョンアップ・stdin スキーマ変化の自動監視。
    新キー (例: rate_limits のモデル別 weekly) が生えたらログに残る。"""

    BASE = {
        'version': '2.1.199',
        'rate_limits': {
            'five_hour': {'used_percentage': 21, 'resets_at': 1},
            'seven_day': {'used_percentage': 48, 'resets_at': 2},
        },
        'context_window': {'context_window_size': 1000000, 'current_usage': {'input_tokens': 1}},
        'cost': {'total_cost_usd': 1.0},
    }

    def _watch(self, tmp_path, data):
        (tmp_path / '.claude').mkdir(exist_ok=True)
        with patch.object(statusline.Path, 'home', return_value=tmp_path):
            statusline._watch_schema_drift(data)
        log = tmp_path / '.claude' / 'statusline-schema-drift.log'
        return log.read_text() if log.exists() else ''

    def test_first_run_saves_baseline_without_log(self, tmp_path):
        assert self._watch(tmp_path, self.BASE) == ''
        assert (tmp_path / '.claude' / '.statusline_schema_seen.json').exists()

    def test_unchanged_schema_stays_silent(self, tmp_path):
        self._watch(tmp_path, self.BASE)
        assert self._watch(tmp_path, self.BASE) == ''

    def test_new_rate_limit_key_is_logged(self, tmp_path):
        self._watch(tmp_path, self.BASE)
        changed = json.loads(json.dumps(self.BASE))
        changed['version'] = '2.2.0'
        changed['rate_limits']['seven_day_fable'] = {'used_percentage': 57, 'resets_at': 3}
        log = self._watch(tmp_path, changed)
        assert '+seven_day_fable' in log
        assert 'CC 2.2.0 new fields' in log

    def test_new_key_logged_only_once(self, tmp_path):
        self._watch(tmp_path, self.BASE)
        changed = json.loads(json.dumps(self.BASE))
        changed['rate_limits']['seven_day_fable'] = {'used_percentage': 57, 'resets_at': 3}
        self._watch(tmp_path, changed)
        # 同じ新キーが再度現れても、和集合に入っているので二度目はログしない
        log = self._watch(tmp_path, changed)
        assert log.count('+seven_day_fable') == 1

    def test_version_only_bump_stays_silent(self, tmp_path):
        self._watch(tmp_path, self.BASE)
        changed = dict(self.BASE, version='2.2.0')
        assert self._watch(tmp_path, changed) == ''

    def test_removed_key_stays_silent(self, tmp_path):
        self._watch(tmp_path, self.BASE)
        smaller = json.loads(json.dumps(self.BASE))
        del smaller['rate_limits']['seven_day']
        del smaller['cost']
        assert self._watch(tmp_path, smaller) == ''

    def test_version_flapping_stays_silent(self, tmp_path):
        self._watch(tmp_path, dict(self.BASE, version='2.1.203'))
        assert self._watch(tmp_path, dict(self.BASE, version='2.1.198')) == ''
        assert self._watch(tmp_path, dict(self.BASE, version='2.1.203')) == ''

    def test_non_dict_input_is_safe(self, tmp_path):
        assert self._watch(tmp_path, None) == ''
        assert self._watch(tmp_path, 'oops') == ''


class TestSmoke:
    _run = staticmethod(_run_statusline)

    def _assert_output(self, result):
        """Common assertions: exit 0, meaningful stdout, no stderr errors."""
        assert result.returncode == 0
        assert len(result.stdout.strip()) > 20, "stdout is suspiciously empty"
        assert "AttributeError" not in result.stderr
        assert "NoneType" not in result.stderr

    def test_200k_context(self):
        data = json.dumps({
            "model": {"display_name": "Opus 4.6"},
            "context_window": {
                "context_window_size": 200000,
                "total_input_tokens": 60000,
                "total_output_tokens": 8000,
                "current_usage": {
                    "input_tokens": 6000,
                    "output_tokens": 8000,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 54000,
                },
                "used_percentage": 30,
            },
        })
        result = self._run(data)
        self._assert_output(result)
        plain = re.sub(r'\x1b\[[0-9;]*m', '', result.stdout)
        assert '[30%] 60.0K/200.0K' in plain
        assert '90% cached' in plain

    def test_1m_context(self):
        data = json.dumps({
            "model": {"display_name": "Sonnet 4"},
            "context_window": {
                "context_window_size": 1000000,
                # Older payloads may carry cumulative totals; current_usage
                # is the authoritative per-component context snapshot.
                "total_input_tokens": 900000,
                "total_output_tokens": 80000,
                "current_usage": {
                    "input_tokens": 40000,
                    "output_tokens": 8000,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 360000,
                },
                "used_percentage": 40,
            },
        })
        result = self._run(data)
        self._assert_output(result)
        plain = re.sub(r'\x1b\[[0-9;]*m', '', result.stdout)
        assert '[40%] 400.0K/1.0M' in plain
        assert '90% cached' in plain

    def test_haiku_cost_fallback_uses_current_request(self):
        # Exercise the displayed fallback rather than just its rate table.
        data = json.dumps({
            'agent': {'name': 'pricing-fixture'},
            'model': {'id': 'claude-haiku-5-5', 'display_name': 'Haiku 5.5'},
            'cost': {'total_cost_usd': 0},
            'context_window': {
                'context_window_size': 1000000,
                'current_usage': {'input_tokens': 100000, 'output_tokens': 100000,
                                  'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 0},
            },
        })
        result = self._run(data)
        self._assert_output(result)
        assert '$0.06' in result.stdout

    def test_empty_input(self):
        result = self._run("")
        # Should not crash (empty input is valid — shows default state)
        assert result.returncode == 0

    def test_error_log_omits_input_and_dump_remains_opt_in(self, tmp_path, monkeypatch):
        directory = tmp_path / '.claude'
        directory.mkdir()
        monkeypatch.setenv('HOME', str(tmp_path))
        monkeypatch.setenv('STATUSLINE_CCSTATUSBAR_BIN', str(tmp_path / 'absent'))
        monkeypatch.delenv('STATUSLINE_DUMP_STDIN', raising=False)
        sentinel = 'TEST_ONLY_PRIVATE_VALUE_12345'
        # A schema error in one field must not copy unrelated private fields.
        payload = json.dumps({'cost': None, 'integration_token': sentinel})
        result = self._run(payload)
        self._assert_output(result)
        log = directory / 'statusline-error.log'
        assert 'AttributeError' in log.read_text()
        assert sentinel not in log.read_text()
        if os.name != 'nt':
            assert log.stat().st_mode & 0o777 == 0o600

        dump = tmp_path / 'explicit-debug.log'
        monkeypatch.setenv('STATUSLINE_DUMP_STDIN', str(dump))
        self._assert_output(self._run(payload))
        assert sentinel in dump.read_text()
        assert sentinel not in log.read_text()

        # An unavailable error log must not turn the safe fallback into a crash.
        log.unlink()
        log.mkdir()
        self._assert_output(self._run(payload))

    def test_minimal_input(self):
        data = json.dumps({"model": {"display_name": "Opus 4.6"}})
        result = self._run(data)
        self._assert_output(result)

    def test_exceeds_200k(self):
        """exceeds_200k が来ても PREMIUM/PRM/>200K バッジは出さない (v1.0.20 で全廃)"""
        data = json.dumps({
            "model": {"display_name": "Opus 4.6"},
            "exceeds_200k_tokens": True,
            "context_window": {
                "context_window_size": 1000000,
                "used_percentage": 35,
            },
        })
        result = self._run(data)
        self._assert_output(result)
        assert 'PREMIUM' not in result.stdout
        assert 'PRM' not in result.stdout
        assert '>200K' not in result.stdout

    def test_null_current_usage(self, tmp_path):
        """A null snapshot must not resurrect pre-compaction transcript usage."""
        transcript = tmp_path / 'before-compact.jsonl'
        transcript.write_text(json.dumps({
            'type': 'assistant',
            'message': {'usage': {'input_tokens': 10000, 'output_tokens': 5000,
                                  'cache_creation_input_tokens': 0,
                                  'cache_read_input_tokens': 90000}},
        }) + '\n', encoding='utf-8')
        data = json.dumps({
            "session_id": "test-null-usage",
            "transcript_path": str(transcript),
            "cwd": "/tmp",
            "model": {"id": "claude-sonnet-4-6", "display_name": "Sonnet 4.6"},
            "workspace": {"current_dir": "/tmp", "project_dir": "/tmp", "added_dirs": []},
            "version": "2.1.47",
            "output_style": {"name": "default"},
            "cost": {
                "total_cost_usd": 0,
                "total_duration_ms": 1800,
                "total_api_duration_ms": 0,
                "total_lines_added": 0,
                "total_lines_removed": 0,
            },
            "context_window": {
                "total_input_tokens": 0,
                "total_output_tokens": 0,
                "context_window_size": 200000,
                "current_usage": None,
                "used_percentage": None,
                "remaining_percentage": None,
            },
            "exceeds_200k_tokens": False,
        })
        result = self._run(data)
        self._assert_output(result)
        plain = re.sub(r'\x1b\[[0-9;]*m', '', result.stdout)
        assert '[0%] 0/200.0K' in plain
        assert 'cached' not in plain

    def test_current_usage_without_percentage(self):
        data = json.dumps({
            'context_window': {
                'context_window_size': 200000,
                'current_usage': {
                    'input_tokens': 6000, 'output_tokens': 8000,
                    'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 54000,
                },
            },
        })
        result = self._run(data)
        self._assert_output(result)
        plain = re.sub(r'\x1b\[[0-9;]*m', '', result.stdout)
        assert '[30%] 60.0K/200.0K' in plain
        assert '90% cached' in plain

    def test_no_used_percentage_uses_200k_denominator(self):
        """Regression: fallback display denominator must use context_window_size (200K), not compaction_threshold (160K).

        Verifies that /200K (not /160K) appears in the statusline when used_percentage is absent.
        """
        data = json.dumps({
            "model": {"id": "claude-sonnet-4-6", "display_name": "Sonnet 4.6"},
            "context_window": {
                "context_window_size": 200000,
                "current_usage": None,
                "used_percentage": None,
                "remaining_percentage": None,
            },
        })
        result = self._run(data)
        self._assert_output(result)

        # Strip ANSI codes for numeric checks
        plain = re.sub(r'\x1b\[[0-9;]*m', '', result.stdout)

        # Denominator must be 200K (context_window_size), not 160K (compaction_threshold)
        assert '/200' in plain, f"Expected /200K denominator but got: {plain!r}"
        assert '/160' not in plain, f"Got /160K denominator leak in: {plain!r}"

    # --- stdin robustness (T4): schema drift must not crash main() ---

    def test_missing_context_window_block(self):
        """If Claude Code drops `context_window`, statusline must still produce output."""
        data = json.dumps({
            "session_id": "test-no-context-window",
            "model": {"id": "claude-opus-4-7", "display_name": "Claude Opus 4.7"},
            "workspace": {"current_dir": "/tmp"},
            "cost": {"total_cost_usd": 0.0},
        })
        result = self._run(data)
        self._assert_output(result)

    def test_missing_rate_limits_block(self):
        """rate_limits absent → no sparkline data, but no crash."""
        data = json.dumps({
            "session_id": "test-no-rate-limits",
            "model": {"id": "claude-opus-4-7", "display_name": "Claude Opus 4.7"},
            "context_window": {"context_window_size": 1000000, "used_percentage": 12},
            "workspace": {"current_dir": "/tmp"},
        })
        result = self._run(data)
        self._assert_output(result)

    def test_model_id_only_no_display_name(self):
        """`model.display_name` missing — fallback should still produce output."""
        data = json.dumps({
            "session_id": "test-id-only",
            "model": {"id": "claude-opus-4-7"},
            "context_window": {"context_window_size": 1000000, "used_percentage": 5},
        })
        result = self._run(data)
        self._assert_output(result)

    def test_schema_drift_emits_stderr_only_when_debug(self):
        """STATUSLINE_DEBUG=1 surfaces drift; default mode is silent."""
        # Force a drift (camelCase + missing rate_limits) to trip the diagnostic.
        bad = json.dumps({
            "sessionId": "test-camel",  # camelCase only
            "model": {"id": "claude-opus-4-7"},
            "contextWindow": {"context_window_size": 200000},  # wrong casing
        })
        # Silent by default.
        silent = _run_statusline(bad, env={'STATUSLINE_DEBUG': '0'})
        assert 'stdin schema drift' not in silent.stderr

        # Loud when STATUSLINE_DEBUG=1.
        loud = _run_statusline(bad, env={'STATUSLINE_DEBUG': '1'})
        assert loud.returncode == 0  # crash-free regardless
        assert 'stdin schema drift' in loud.stderr


# ============================================
# Cache Tests
# ============================================

class TestBlockStatsCache:
    """Tests for _get_cached_block_data() 30s TTL file cache."""

    FAKE_FINGERPRINT = {'/fake/transcript.jsonl': [1234567890, 100]}

    def _make_cache_data(self, session_id="test-session", age=0):
        """Build valid cache data dict."""
        return {
            'timestamp': time.time() - age,
            'session_id': session_id,
            'transcript_fingerprint': self.FAKE_FINGERPRINT,
            'block_stats': {
                'start_time': '2026-02-26T05:00:00',
                'duration_seconds': 3600,
                'total_tokens': 100000,
                'input_tokens': 60000,
                'output_tokens': 40000,
                'cache_creation': 5000,
                'cache_read': 20000,
                'total_messages': 50,
            },
            'current_block': {
                'start_time': '2026-02-26T05:00:00',
                'end_time': '2026-02-26T10:00:00',
                'actual_end_time': '2026-02-26T06:00:00',
                'duration_seconds': 3600,
                'is_active': True,
                'messages': [
                    {
                        'timestamp': '2026-02-26T05:30:00+09:00',
                        'session_id': 'test-session',
                        'type': 'assistant',
                        'usage': {'input_tokens': 1000, 'output_tokens': 500},
                        'uuid': 'msg-1',
                        'requestId': 'req-1',
                    }
                ],
            },
        }

    def test_cache_hit_within_ttl(self, tmp_path):
        """Fresh cache returns data without recomputation."""
        cache_file = tmp_path / '.block_stats_cache.json'
        data = self._make_cache_data(age=5)
        import json as _json
        cache_file.write_text(_json.dumps(data))

        with patch.object(statusline, '_get_block_stats_cache_file', return_value=cache_file), \
             patch.object(statusline, '_get_transcript_fingerprint', return_value=(self.FAKE_FINGERPRINT, [])):
            with patch.object(statusline, 'load_all_messages_chronologically') as mock_load:
                bs, cb = statusline._get_cached_block_data('test-session')
                mock_load.assert_not_called()

        assert bs is not None
        assert bs['total_tokens'] == 100000
        assert isinstance(bs['start_time'], datetime)
        assert cb is not None
        assert len(cb['messages']) == 1
        assert isinstance(cb['messages'][0]['timestamp'], datetime)

    def test_stale_cache_served_while_refreshing(self, tmp_path):
        """Past the TTL, the stale cache is returned and rebuilt in the background."""
        cache_file = tmp_path / '.block_stats_cache.json'
        data = self._make_cache_data(age=statusline.BLOCK_STATS_REFRESH_INTERVAL + 10)  # stale, due a rebuild
        import json as _json
        cache_file.write_text(_json.dumps(data))

        with patch.object(statusline, '_get_block_stats_cache_file', return_value=cache_file), \
             patch.object(statusline, '_get_transcript_fingerprint', return_value=(self.FAKE_FINGERPRINT, [])), \
             patch.object(statusline, '_refresh_block_cache_in_background') as mock_refresh:
            with patch.object(statusline, 'load_all_messages_chronologically', return_value=[]) as mock_load:
                bs, cb = statusline._get_cached_block_data('test-session')
                mock_load.assert_not_called()
                mock_refresh.assert_called_once()
                assert bs is not None

    def test_stale_cache_not_rebuilt_too_often(self, tmp_path):
        """Between the TTL and the refresh interval, the stale cache is served with no rebuild."""
        cache_file = tmp_path / '.block_stats_cache.json'
        import json as _json
        cache_file.write_text(_json.dumps(self._make_cache_data(age=60)))

        with patch.object(statusline, '_get_block_stats_cache_file', return_value=cache_file), \
             patch.object(statusline, '_get_transcript_fingerprint', return_value=({'other': [1, 2]}, [])), \
             patch.object(statusline, '_refresh_block_cache_in_background') as mock_refresh:
            bs, cb = statusline._get_cached_block_data('test-session')
            assert bs is not None
            mock_refresh.assert_not_called()

    def test_cache_miss_past_stale_window(self, tmp_path):
        """A cache older than the stale window is not served; a rebuild is scheduled."""
        cache_file = tmp_path / '.block_stats_cache.json'
        data = self._make_cache_data(age=statusline.BLOCK_STATS_STALE_MAX + 60)
        import json as _json
        cache_file.write_text(_json.dumps(data))

        with patch.object(statusline, '_get_block_stats_cache_file', return_value=cache_file), \
             patch.object(statusline, '_get_transcript_fingerprint', return_value=(self.FAKE_FINGERPRINT, [])), \
             patch.object(statusline, '_refresh_block_cache_in_background') as mock_refresh:
            assert statusline._get_cached_block_data('test-session') == (None, None)
            mock_refresh.assert_called_once()

    def test_cache_hit_different_session(self, tmp_path):
        """Cache is shared across sessions — different session_id still hits."""
        cache_file = tmp_path / '.block_stats_cache.json'
        data = self._make_cache_data(session_id='other-session', age=5)
        import json as _json
        cache_file.write_text(_json.dumps(data))

        with patch.object(statusline, '_get_block_stats_cache_file', return_value=cache_file), \
             patch.object(statusline, '_get_transcript_fingerprint', return_value=(self.FAKE_FINGERPRINT, [])):
            with patch.object(statusline, 'load_all_messages_chronologically', return_value=[]) as mock_load:
                bs, cb = statusline._get_cached_block_data('test-session')
                mock_load.assert_not_called()
                assert bs is not None

    def test_cache_miss_no_file(self, tmp_path):
        """No cache file: the scan is moved to the background and nothing is shown yet."""
        cache_file = tmp_path / '.block_stats_cache.json'

        with patch.object(statusline, '_get_block_stats_cache_file', return_value=cache_file), \
             patch.object(statusline, '_get_transcript_fingerprint', return_value=(self.FAKE_FINGERPRINT, [])), \
             patch.object(statusline, '_refresh_block_cache_in_background') as mock_refresh:
            with patch.object(statusline, 'load_all_messages_chronologically', return_value=[]) as mock_load:
                assert statusline._get_cached_block_data('test-session') == (None, None)
                mock_load.assert_not_called()
                mock_refresh.assert_called_once()

    def test_force_refresh_scans_and_ignores_cache(self, tmp_path):
        """The background rebuild recomputes even when a fresh cache exists."""
        cache_file = tmp_path / '.block_stats_cache.json'
        import json as _json
        cache_file.write_text(_json.dumps(self._make_cache_data(age=5)))

        with patch.object(statusline, '_get_block_stats_cache_file', return_value=cache_file), \
             patch.object(statusline, '_get_transcript_fingerprint', return_value=(self.FAKE_FINGERPRINT, [])):
            with patch.object(statusline, 'load_all_messages_chronologically', return_value=[]) as mock_load:
                statusline._get_cached_block_data('test-session', force_refresh=True)
                mock_load.assert_called_once()

    def test_cache_written_after_computation(self, tmp_path):
        """Cache file is created after a fresh computation."""
        cache_file = tmp_path / '.block_stats_cache.json'

        mock_block = {
            'start_time': datetime(2026, 2, 26, 5, 0, tzinfo=timezone.utc).replace(tzinfo=None),
            'end_time': datetime(2026, 2, 26, 10, 0, tzinfo=timezone.utc).replace(tzinfo=None),
            'actual_end_time': datetime(2026, 2, 26, 6, 0, tzinfo=timezone.utc).replace(tzinfo=None),
            'duration_seconds': 3600,
            'is_active': True,
            'messages': [],
        }
        mock_stats = {
            'start_time': datetime(2026, 2, 26, 5, 0),
            'duration_seconds': 3600,
            'total_tokens': 5000,
            'input_tokens': 3000,
            'output_tokens': 2000,
            'cache_creation': 0,
            'cache_read': 0,
            'total_messages': 10,
        }

        with patch.object(statusline, '_get_block_stats_cache_file', return_value=cache_file), \
             patch.object(statusline, '_get_transcript_fingerprint', return_value=(self.FAKE_FINGERPRINT, [])):
            with patch.object(statusline, 'load_all_messages_chronologically', return_value=[]):
                with patch.object(statusline, 'detect_five_hour_blocks', return_value=[mock_block]):
                    with patch.object(statusline, 'find_current_session_block', return_value=mock_block):
                        with patch.object(statusline, 'calculate_block_statistics_with_deduplication', return_value=mock_stats):
                            bs, cb = statusline._get_cached_block_data('test-session', force_refresh=True)

        assert cache_file.exists()
        import json as _json
        cached = _json.loads(cache_file.read_text())
        assert 'session_id' not in cached
        assert cached['block_stats']['total_tokens'] == 5000
        assert cached['transcript_fingerprint'] == self.FAKE_FINGERPRINT


class TestTranscriptStatsCache:
    """Per-transcript stats cache that only parses newly appended lines."""

    USER = '{"type":"user","timestamp":"2026-02-26T05:00:00Z"}\n'

    @staticmethod
    def _assistant(inp, out):
        return ('{"type":"assistant","message":{"usage":{"input_tokens":%d,"output_tokens":%d,'
                '"cache_creation_input_tokens":0,"cache_read_input_tokens":0}}}\n' % (inp, out))

    def _run(self, transcript, cache_file):
        with patch.object(statusline, '_get_transcript_stats_cache_file', return_value=cache_file):
            return statusline.calculate_tokens_from_transcript(transcript)

    def test_appended_lines_update_stats(self, tmp_path):
        transcript = tmp_path / 'transcript.jsonl'
        cache_file = tmp_path / 'cache.json'
        transcript.write_text(self.USER + self._assistant(100, 10))
        first = self._run(transcript, cache_file)
        assert first[1] == 2 and first[5] == 100
        with open(transcript, 'a') as f:
            f.write(self.USER + self._assistant(300, 30))
        second = self._run(transcript, cache_file)
        assert second[1] == 4 and second[3] == 2 and second[5] == 300 and second[6] == 30

    def test_only_new_bytes_are_parsed(self, tmp_path):
        transcript = tmp_path / 'transcript.jsonl'
        cache_file = tmp_path / 'cache.json'
        transcript.write_text(self.USER * 5)
        self._run(transcript, cache_file)
        with open(transcript, 'a') as f:
            f.write(self.USER)
        with patch.object(statusline, '_apply_transcript_entry') as apply:
            self._run(transcript, cache_file)
        assert apply.call_count == 1

    def test_partial_last_line_waits(self, tmp_path):
        transcript = tmp_path / 'transcript.jsonl'
        cache_file = tmp_path / 'cache.json'
        transcript.write_text(self.USER + '{"type":"user"')
        assert self._run(transcript, cache_file)[1] == 1
        with open(transcript, 'a') as f:
            f.write(',"timestamp":"2026-02-26T05:01:00Z"}\n')
        assert self._run(transcript, cache_file)[1] == 2

    def test_rewritten_file_starts_over(self, tmp_path):
        transcript = tmp_path / 'transcript.jsonl'
        cache_file = tmp_path / 'cache.json'
        transcript.write_text(self.USER * 3)
        self._run(transcript, cache_file)
        transcript.write_text(self.USER)  # shorter than the cached offset
        assert self._run(transcript, cache_file)[1] == 1

# ============================================
# Test Group 1: get_total_tokens() — Token aggregation
# ============================================


class TestGetTotalTokens:
    def test_none_returns_zero(self):
        assert statusline.get_total_tokens(None) == 0

    def test_empty_dict_returns_zero(self):
        assert statusline.get_total_tokens({}) == 0

    def test_input_output_only(self):
        usage = {'input_tokens': 1000, 'output_tokens': 500}
        assert statusline.get_total_tokens(usage) == 1500

    def test_cache_snake_case(self):
        usage = {
            'input_tokens': 100,
            'output_tokens': 50,
            'cache_creation_input_tokens': 200,
            'cache_read_input_tokens': 300,
        }
        assert statusline.get_total_tokens(usage) == 650

    def test_camel_case(self):
        usage = {
            'input_tokens': 100,
            'output_tokens': 50,
            'cacheCreationInputTokens': 200,
            'cacheReadInputTokens': 300,
        }
        assert statusline.get_total_tokens(usage) == 650

    def test_all_fields_mixed(self):
        """snake_case fields take priority over camelCase."""
        usage = {
            'input_tokens': 1000,
            'output_tokens': 2000,
            'cache_creation_input_tokens': 500,
            'cache_read_input_tokens': 300,
            'cacheCreationInputTokens': 9999,  # should be ignored
        }
        assert statusline.get_total_tokens(usage) == 3800


# ============================================
# Test Group 2: get_git_info() — Git integration
# ============================================


class TestGetGitInfo:
    def test_normal_branch_and_status(self, tmp_path):
        git_dir = tmp_path / '.git'
        git_dir.mkdir()
        (git_dir / 'HEAD').write_text('ref: refs/heads/main\n')

        porcelain = " M file1.py\n M file2.py\n?? new_file.txt\n"
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(stdout=porcelain, returncode=0)
            branch, modified, untracked = statusline.get_git_info(str(tmp_path))

        assert branch == 'main'
        assert modified == 2
        assert untracked == 1

    def test_no_git_dir(self, tmp_path):
        branch, modified, untracked = statusline.get_git_info(str(tmp_path))
        assert branch is None
        assert modified == 0
        assert untracked == 0

    def test_git_status_timeout(self, tmp_path):
        git_dir = tmp_path / '.git'
        git_dir.mkdir()
        (git_dir / 'HEAD').write_text('ref: refs/heads/feature-x\n')

        with patch('subprocess.run', side_effect=subprocess.TimeoutExpired('git', 1)):
            branch, modified, untracked = statusline.get_git_info(str(tmp_path))

        assert branch == 'feature-x'
        assert modified is None  # unknown, rendered as "M?" rather than a false 0
        assert untracked is None

    def test_worktree_git_file_branch(self, tmp_path):
        main_git = tmp_path / 'main' / '.git'
        wt_git_dir = main_git / 'worktrees' / 'feat'
        wt_git_dir.mkdir(parents=True)
        (wt_git_dir / 'HEAD').write_text('ref: refs/heads/feat-branch\n')
        wt = tmp_path / 'wt'
        wt.mkdir()
        (wt / '.git').write_text(f'gitdir: {wt_git_dir}\n')

        with patch('subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(stdout='', returncode=0)
            branch, modified, untracked = statusline.get_git_info(str(wt))

        assert branch == 'feat-branch'
        assert modified == 0

    def test_every_git_call_skips_optional_locks(self):
        """A killed git process must never leave index.lock behind."""
        import ast
        src = Path(statusline.__file__).read_text()
        calls = [n for n in ast.walk(ast.parse(src))
                 if isinstance(n, ast.List) and n.elts
                 and isinstance(n.elts[0], ast.Constant) and n.elts[0].value == 'git']
        assert calls, "expected at least one git invocation"
        for node in calls:
            assert (len(node.elts) > 1 and isinstance(node.elts[1], ast.Constant)
                    and node.elts[1].value == '--no-optional-locks'), f"line {node.lineno}"

    def test_detached_head(self, tmp_path):
        git_dir = tmp_path / '.git'
        git_dir.mkdir()
        (git_dir / 'HEAD').write_text('abc123def456\n')

        with patch('subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(stdout='', returncode=0)
            branch, modified, untracked = statusline.get_git_info(str(tmp_path))

        assert branch is None  # not a ref: line
        assert modified == 0
        assert untracked == 0


# ============================================
# Test Group 3: convert_utc_to_local() / convert_local_to_utc()
# ============================================


class TestTimezoneConversions:
    def test_aware_utc_to_local(self):
        utc_time = datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        local = statusline.convert_utc_to_local(utc_time)
        assert local.tzinfo is not None
        # Round-trip: converting back to UTC should match original
        back_to_utc = local.astimezone(timezone.utc)
        assert back_to_utc == utc_time

    def test_naive_datetime_treated_as_utc(self):
        naive = datetime(2026, 1, 15, 12, 0, 0)
        local = statusline.convert_utc_to_local(naive)
        assert local.tzinfo is not None

    def test_roundtrip(self):
        utc_time = datetime(2026, 6, 15, 18, 30, 0, tzinfo=timezone.utc)
        local = statusline.convert_utc_to_local(utc_time)
        back = statusline.convert_local_to_utc(local)
        assert abs((back - utc_time).total_seconds()) < 1

    def test_convert_local_to_utc_naive(self):
        naive = datetime(2026, 1, 15, 12, 0, 0)
        result = statusline.convert_local_to_utc(naive)
        # Naive is treated as UTC by replace(tzinfo=utc)
        assert result.tzinfo == timezone.utc
        assert result.hour == 12


class TestGetApiSessionTimeRange:
    """Window display must show the actual 5h boundaries (resets_at is
    exact-minute, not hour-aligned). Rounding to the nearest hour placed
    "now" outside the displayed window: a 8:40pm-1:40am block rendered as
    9pm-2am while the clock still read 8:47pm."""

    def _local_tz(self):
        return datetime.now().astimezone().tzinfo

    def test_exact_minutes_preserved(self):
        # resets at 1:40 local -> window is 20:40-1:40, NOT 21:00-2:00
        resets = datetime(2026, 6, 12, 1, 40, tzinfo=self._local_tz())
        result = statusline.get_api_session_time_range(
            {'five_hour': {'resets_at': resets.isoformat()}})
        assert result == ('20:40', '1:40')

    def test_on_the_hour(self):
        resets = datetime(2026, 6, 12, 8, 0, tzinfo=self._local_tz())
        result = statusline.get_api_session_time_range(
            {'five_hour': {'resets_at': resets.isoformat()}})
        assert result == ('3:00', '8:00')

    def test_missing_data_returns_none(self):
        assert statusline.get_api_session_time_range(None) is None
        assert statusline.get_api_session_time_range({}) is None
        assert statusline.get_api_session_time_range({'five_hour': {}}) is None


# ============================================
# Test Group 4: detect_five_hour_blocks()
# ============================================


class TestDetectFiveHourBlocks:
    def _make_msg(self, ts, session_id='s1'):
        """Build a minimal message dict with a naive UTC timestamp."""
        return {
            'timestamp': ts,
            'session_id': session_id,
            'type': 'assistant',
            'usage': {'input_tokens': 100, 'output_tokens': 50},
        }

    def test_empty_list(self):
        assert statusline.detect_five_hour_blocks([]) == []

    def test_single_cluster_within_one_hour(self):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        msgs = [
            self._make_msg(now - timedelta(minutes=30)),
            self._make_msg(now - timedelta(minutes=20)),
            self._make_msg(now - timedelta(minutes=10)),
        ]
        blocks = statusline.detect_five_hour_blocks(msgs)
        assert len(blocks) == 1
        assert len(blocks[0]['messages']) == 3

    def test_two_groups_with_gap(self):
        """6-hour gap between groups should produce 2 blocks."""
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        group1 = [
            self._make_msg(now - timedelta(hours=5, minutes=50)),
            self._make_msg(now - timedelta(hours=5, minutes=40)),
        ]
        group2 = [
            self._make_msg(now - timedelta(minutes=20)),
            self._make_msg(now - timedelta(minutes=10)),
        ]
        blocks = statusline.detect_five_hour_blocks(group1 + group2)
        assert len(blocks) == 2

    def test_boundary_within_five_hours(self):
        """Messages within 5h of floored block start should stay in one block."""
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        # Start within last 4h so all fit in 6h recency + 5h block window
        start = now - timedelta(hours=3)
        msgs = [
            self._make_msg(start),
            self._make_msg(start + timedelta(hours=1)),
            self._make_msg(start + timedelta(hours=2, minutes=50)),
        ]
        blocks = statusline.detect_five_hour_blocks(msgs)
        assert len(blocks) == 1

    def test_is_active_flag(self):
        """Recent messages should mark the block as active."""
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        msgs = [self._make_msg(now - timedelta(seconds=30))]
        with patch('statusline.datetime') as mock_dt:
            # Make sure now() returns our 'now'
            mock_dt.now.return_value = now.replace(tzinfo=timezone.utc)
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            blocks = statusline.detect_five_hour_blocks(msgs)
        assert len(blocks) == 1
        assert blocks[0]['is_active'] is True


# ============================================
# Test Group 5: generate_real_burn_timeline()
# ============================================


class TestGenerateRealBurnTimeline:
    def test_no_messages(self):
        result = statusline.generate_real_burn_timeline({}, None)
        assert result == [0] * 20

    def test_single_message(self):
        start = datetime(2026, 3, 1, 10, 0, 0)  # naive UTC
        block_stats = {'start_time': start}
        msg = {
            'type': 'assistant',
            'usage': {'input_tokens': 500, 'output_tokens': 200},
            'timestamp': start + timedelta(minutes=7),  # segment 0
        }
        current_block = {'messages': [msg]}
        result = statusline.generate_real_burn_timeline(block_stats, current_block)
        assert result[0] == 700  # 500 + 200
        assert sum(result[1:]) == 0  # all other segments zero

    def test_multiple_segments(self):
        start = datetime(2026, 3, 1, 10, 0, 0)
        block_stats = {'start_time': start}
        msgs = [
            {
                'type': 'assistant',
                'usage': {'input_tokens': 100, 'output_tokens': 50},
                'timestamp': start + timedelta(minutes=5),  # segment 0
            },
            {
                'type': 'assistant',
                'usage': {'input_tokens': 200, 'output_tokens': 100},
                'timestamp': start + timedelta(minutes=20),  # segment 1
            },
            {
                'type': 'assistant',
                'usage': {'input_tokens': 300, 'output_tokens': 150},
                'timestamp': start + timedelta(minutes=60),  # segment 4
            },
        ]
        current_block = {'messages': msgs}
        result = statusline.generate_real_burn_timeline(block_stats, current_block)
        assert result[0] == 150   # 100+50
        assert result[1] == 300   # 200+100
        assert result[4] == 450   # 300+150

    def test_total_matches_message_sum(self):
        start = datetime(2026, 3, 1, 10, 0, 0)
        block_stats = {'start_time': start}
        msgs = []
        expected_total = 0
        for i in range(5):
            tokens = (i + 1) * 100
            msgs.append({
                'type': 'assistant',
                'usage': {'input_tokens': tokens, 'output_tokens': 0},
                'timestamp': start + timedelta(minutes=i * 20),
            })
            expected_total += tokens
        current_block = {'messages': msgs}
        result = statusline.generate_real_burn_timeline(block_stats, current_block)
        assert sum(result) == expected_total


# ============================================
# Test Group 6: build_line1_parts()
# ============================================


class TestBuildLine1Parts:
    @staticmethod
    def _make_ctx(**overrides):
        base = {
            'model': 'Claude Opus 4.6',
            'git_branch': 'main',
            'modified_files': 2,
            'untracked_files': 1,
            'current_dir': 'statusline',
            'active_files': 3,
            'total_messages': 50,
            'lines_added': 10,
            'lines_removed': 5,
            'error_count': 2,
            'session_cost': 1.23,
            'context_size': 200000,
        }
        base.update(overrides)
        return base

    def test_default_non_metered(self):
        """非従量モデル: 削減後の Line 1 はモデル/dir/branch/⚠️のみ。コスト非表示"""
        ctx = self._make_ctx()
        parts = statusline.build_line1_parts(ctx)
        joined = statusline.strip_ansi(" ".join(parts))
        assert 'Opus 4.6' in joined
        assert 'main' in joined
        assert 'statusline' in joined
        assert '$1.23' not in joined  # 非従量ではコスト非表示
        assert '📝' not in joined     # active files は廃止
        assert '+10' not in joined and '-5' not in joined  # 行増減は廃止
        # Directory should appear before git branch
        dir_pos = joined.index('statusline')
        branch_pos = joined.index('main')
        assert dir_pos < branch_pos, "Directory should appear before git branch"

    def test_external_labels_are_sanitized_in_every_layout(self):
        # Printable Unicode survives; controls from a path/model/branch cannot
        # add lines or terminal commands. Exercise the independent formatters.
        label = '安全👩\u200d💻\x1b[31m\x1b[2J\x1b]52;c;payload\x07\n\r\t\x00\x9b2J\u202e'
        ctx = self._make_ctx(model=label, current_dir=label, git_branch=label,
                             pr={'number': label}, show_line1=True,
                             show_line2=False, show_line3=False, show_line4=False)
        outputs = [' '.join(statusline.build_line1_parts(ctx)),
                   *statusline.format_output_compact(ctx),
                   *statusline.format_output_tight(ctx),
                   statusline.format_agent_line(dict(ctx, percentage=40), label)]
        for output in outputs:
            assert '安全' in output
            assert not any(c in output for c in ('\x1b', '\x07', '\x00', '\x9b', '\n', '\r', '\t', '\u202e'))
            assert 'payload' not in output
        assert '👩\u200d💻' in outputs[0]

    def test_sanitizing_labels_preserves_our_own_colors(self, monkeypatch):
        monkeypatch.delenv('NO_COLOR', raising=False)
        monkeypatch.delenv('STATUSLINE_NO_COLOR', raising=False)
        result = statusline.format_model_badge({'model': '\x1b[2JClaude Opus 4.6'})
        assert statusline.Colors.BRIGHT_YELLOW in result
        assert '\x1b[2J' not in result
        assert statusline.strip_ansi(result) == '[Opus 4.6]'

    def test_all_flags_false(self):
        ctx = self._make_ctx()
        parts = statusline.build_line1_parts(
            ctx,
            include_errors=False,
            include_cost=False,
            include_dir=False,
        )
        joined = statusline.strip_ansi(" ".join(parts))
        # Model and branch should remain
        assert 'Opus 4.6' in joined
        assert 'main' in joined
        # These should be absent
        assert '$1.23' not in joined
        assert 'statusline' not in joined

    def test_tight_model(self):
        ctx = self._make_ctx()
        parts = statusline.build_line1_parts(ctx, tight_model=True)
        joined = statusline.strip_ansi(" ".join(parts))
        assert 'Op4.6' in joined

    def test_truncation(self):
        ctx = self._make_ctx(git_branch='very-long-branch-name-exceeds-limit')
        parts = statusline.build_line1_parts(ctx, max_branch_len=10, max_dir_len=5)
        joined = statusline.strip_ansi(" ".join(parts))
        assert '...' in joined  # truncation applied

    def test_metered_shows_cost_and_extra(self):
        """従量モデル: 💰従量分 + Ext 消化率。バッジは付けない (船長裁定)"""
        ctx = self._make_ctx(
            model='Fable 5',
            metered=True,
            metered_cost=7.36,
            extra_usage={'is_enabled': True, 'used_credits': 1150, 'monthly_limit': 5000},
        )
        parts = statusline.build_line1_parts(ctx)
        joined = statusline.strip_ansi(" ".join(parts))
        assert '[Fable 5]' in joined
        assert '($)' not in joined
        assert '$7.36' in joined
        assert 'Ext 23% $11.50/$50' in joined

    def test_metered_tight_no_badge(self):
        """tight モードもバッジなし"""
        ctx = self._make_ctx(model='Fable 5', metered=True, metered_cost=1.0)
        parts = statusline.build_line1_parts(ctx, tight_model=True)
        joined = statusline.strip_ansi(" ".join(parts))
        assert '[Fab5]' in joined
        assert 'Fab5$' not in joined

    def test_metered_without_extra_usage(self):
        """extra_usage が無効/欠落でも 💰 は出る"""
        ctx = self._make_ctx(model='Fable 5', metered=True, metered_cost=2.50,
                             extra_usage={'is_enabled': False})
        parts = statusline.build_line1_parts(ctx)
        joined = statusline.strip_ansi(" ".join(parts))
        assert '$2.50' in joined
        assert 'Ext' not in joined

    def test_metered_include_cost_false_hides_cost(self):
        ctx = self._make_ctx(model='Fable 5', metered=True, metered_cost=2.50)
        parts = statusline.build_line1_parts(ctx, include_cost=False)
        joined = statusline.strip_ansi(" ".join(parts))
        assert '$2.50' not in joined

    def test_include_extra_false_keeps_cost_drops_ext(self):
        """縮退時は長い Ext を先に落とし、ターン金額は残す"""
        ctx = self._make_ctx(
            model='Fable 5', metered=True, metered_cost=2.50,
            extra_usage={'is_enabled': True, 'used_credits': 1150, 'monthly_limit': 5000},
        )
        parts = statusline.build_line1_parts(ctx, include_extra=False)
        joined = statusline.strip_ansi(" ".join(parts))
        assert '$2.50' in joined
        assert 'Ext' not in joined


class TestIsMeteredModel:
    def test_fable_variants(self):
        assert statusline.is_metered_model('Fable 5')
        assert statusline.is_metered_model('claude-fable-5[1m]')
        assert statusline.is_metered_model('Fable 5 (1M context)', 'claude-fable-5')
        assert statusline.is_metered_model('Unknown', 'claude-fable-5')

    def test_subscription_models(self):
        assert not statusline.is_metered_model('Opus 4.8', 'claude-opus-4-8')
        assert not statusline.is_metered_model('Sonnet 4.6', 'claude-sonnet-4-6')
        assert not statusline.is_metered_model('Haiku 4.5', 'claude-haiku-4-5')
        assert not statusline.is_metered_model('Unknown', '')


class TestCalculateMeteredCostFromTranscript:
    @staticmethod
    def _write_transcript(tmp_path, lines):
        p = tmp_path / 'transcript.jsonl'
        p.write_text('\n'.join(json.dumps(line) for line in lines))
        return p

    @staticmethod
    def _assistant(model, usage, uuid=None, request_id=None):
        d = {'type': 'assistant', 'message': {'model': model, 'usage': usage}}
        if uuid:
            d['uuid'] = uuid
        if request_id:
            d['requestId'] = request_id
        return d

    def test_sums_only_metered_messages(self, tmp_path):
        usage = {'input_tokens': 1_000_000, 'output_tokens': 0,
                 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 0}
        path = self._write_transcript(tmp_path, [
            {'type': 'user', 'message': {'content': 'やって'}},
            self._assistant('claude-fable-5', usage),       # $10.00
            self._assistant('claude-opus-4-8', usage),      # 除外 (サブスク)
        ])
        cost = statusline.calculate_metered_cost_from_transcript(str(path))
        assert abs(cost - 10.00) < 0.001

    def test_resets_at_each_human_turn(self, tmp_path):
        """💰 は直前ターン分のみ。過去ターンの従量費は含めない"""
        usage = {'input_tokens': 1_000_000, 'output_tokens': 0}
        path = self._write_transcript(tmp_path, [
            {'type': 'user', 'message': {'content': '1回目'}},
            self._assistant('claude-fable-5', usage),   # 前ターン: リセットされる
            self._assistant('claude-fable-5', usage),
            {'type': 'user', 'message': {'content': '2回目'}},
            self._assistant('claude-fable-5', usage),   # 直前ターン: $10.00
        ])
        cost = statusline.calculate_metered_cost_from_transcript(str(path))
        assert abs(cost - 10.00) < 0.001

    def test_falls_back_to_last_completed_turn(self, tmp_path):
        """プロンプト直後 (現行ターン無消費) は直前完了ターンの額を返す — 金額が消えない"""
        usage = {'input_tokens': 1_000_000, 'output_tokens': 0}
        path = self._write_transcript(tmp_path, [
            {'type': 'user', 'message': {'content': '1回目'}},
            self._assistant('claude-fable-5', usage),   # 完了ターン: $10.00
            self._assistant('claude-fable-5', usage),   # 計 $20.00
            {'type': 'user', 'message': {'content': '2回目 (送信直後、応答まだ)'}},
        ])
        cost = statusline.calculate_metered_cost_from_transcript(str(path))
        assert abs(cost - 20.00) < 0.001

    def test_fallback_skips_empty_turns(self, tmp_path):
        """無消費ターン (opus だけ等) を挟んでも、最後に消費のあったターンの額が残る"""
        usage = {'input_tokens': 1_000_000, 'output_tokens': 0}
        path = self._write_transcript(tmp_path, [
            {'type': 'user', 'message': {'content': '1回目'}},
            self._assistant('claude-fable-5', usage),   # $10.00
            {'type': 'user', 'message': {'content': '2回目'}},
            self._assistant('claude-opus-4-8', usage),  # 従量ゼロのターン
            {'type': 'user', 'message': {'content': '3回目 (応答まだ)'}},
        ])
        cost = statusline.calculate_metered_cost_from_transcript(str(path))
        assert abs(cost - 10.00) < 0.001

    def test_tool_result_and_meta_do_not_reset(self, tmp_path):
        """tool_result (type:user) や isMeta はターン境界にしない"""
        usage = {'input_tokens': 1_000_000, 'output_tokens': 0}
        path = self._write_transcript(tmp_path, [
            {'type': 'user', 'message': {'content': 'やって'}},
            self._assistant('claude-fable-5', usage),
            {'type': 'user', 'message': {'content': [
                {'type': 'tool_result', 'tool_use_id': 't1', 'content': 'ok'}]}},
            self._assistant('claude-fable-5', usage),
            {'type': 'user', 'isMeta': True, 'message': {'content': 'meta note'}},
            self._assistant('claude-fable-5', usage),
        ])
        cost = statusline.calculate_metered_cost_from_transcript(str(path))
        assert abs(cost - 30.00) < 0.001  # 3 メッセージ全部が同一ターン

    def test_dedup_by_uuid_and_request_id(self, tmp_path):
        usage = {'input_tokens': 0, 'output_tokens': 1_000_000}
        msg = self._assistant('claude-fable-5', usage, uuid='u1', request_id='r1')
        path = self._write_transcript(tmp_path, [msg, msg])
        cost = statusline.calculate_metered_cost_from_transcript(str(path))
        assert abs(cost - 50.00) < 0.001  # 重複は 1 回だけ

    def test_cache_rates_applied(self, tmp_path):
        usage = {'input_tokens': 0, 'output_tokens': 0,
                 'cache_creation': {'ephemeral_5m_input_tokens': 1_000_000,
                                    'ephemeral_1h_input_tokens': 1_000_000},
                 'cache_read_input_tokens': 1_000_000}
        path = self._write_transcript(tmp_path, [self._assistant('claude-fable-5', usage)])
        cost = statusline.calculate_metered_cost_from_transcript(str(path))
        # 5m write 12.5 + 1h write 20.0 + read 1.0 = 33.5
        assert abs(cost - 33.50) < 0.001

    def test_metered_cost_reuses_transcript_cache_and_only_new_records(self, tmp_path):
        usage = {'input_tokens': 1000000, 'output_tokens': 0}
        msg = self._assistant('claude-fable-5', usage, uuid='u1', request_id='r1')
        path = self._write_transcript(tmp_path, [
            {'type': 'user', 'message': {'content': 'first'}}, msg,
        ])
        with open(path, 'a') as f:
            f.write('\n')
        cache = tmp_path / 'stats.json'
        with patch.object(statusline, '_get_transcript_stats_cache_file', return_value=cache), \
             patch.object(statusline, '_transcript_pricing_fingerprint', return_value='policy-a') as policy:
            # main() calculates token stats before asking for metered cost.
            statusline.calculate_tokens_from_transcript(path)
            with patch.object(statusline, '_metered_usage_cost', wraps=statusline._metered_usage_cost) as price:
                assert statusline.calculate_metered_cost_from_transcript(path) == 10.0
                assert price.call_count == 0, 'the already parsed transcript was repriced'
                with open(path, 'a') as f:
                    # Another content block for the same response must stay deduped
                    # even when it lands in a later redraw.
                    f.write(json.dumps(msg) + '\n')
                    f.write(json.dumps(self._assistant('claude-fable-5', usage, uuid='u2', request_id='r2')) + '\n')
                assert statusline.calculate_metered_cost_from_transcript(path) == 20.0
                assert price.call_count == 1
                with open(path, 'a') as f:
                    f.write(json.dumps({'type': 'user', 'message': {'content': 'second'}}) + '\n')
                assert statusline.calculate_metered_cost_from_transcript(path) == 20.0
                with open(path, 'a') as f:
                    f.write(json.dumps(self._assistant('claude-fable-5', usage, uuid='u3', request_id='r3')) + '\n')
                assert statusline.calculate_metered_cost_from_transcript(path) == 10.0
                assert price.call_count == 2
                # Pricing changes have shipped without a version bump. An
                # unchanged transcript must be repriced after a source change.
                version = statusline.__version__
                policy.return_value = 'policy-b'
                price.return_value = 25.0
                assert statusline.calculate_metered_cost_from_transcript(path) == 25.0
                assert statusline.__version__ == version
                # Failure to fingerprint the source must never authorize reuse
                # of an older cache, including a cache with the same None value.
                policy.return_value = None
                for changed_cost in (30.0, 35.0):
                    price.return_value = changed_cost
                    assert statusline.calculate_metered_cost_from_transcript(path) == changed_cost

    def test_metered_cache_handles_partial_tail_and_replacement(self, tmp_path):
        msg = self._assistant('claude-fable-5', {'input_tokens': 1000000, 'output_tokens': 0})
        # Exercise a record longer than the scan chunk without a large fixture.
        long_user = {'type': 'user', 'message': {'content': 'long-record-fixture ' * 128}}
        path = self._write_transcript(tmp_path, [long_user, msg])
        cache = tmp_path / 'stats.json'
        with patch.object(statusline, '_get_transcript_stats_cache_file', return_value=cache), \
             patch.object(statusline, 'TRANSCRIPT_SCAN_CHUNK', 64):
            # A complete JSON record without its newline is displayed but is
            # reread on completion, so it can never be permanently double-counted.
            assert statusline.calculate_metered_cost_from_transcript(path) == 10.0
            assert statusline.calculate_metered_cost_from_transcript(path) == 10.0
            with open(path, 'a') as f:
                f.write('\n' + json.dumps(msg)[:25])
            assert statusline.calculate_metered_cost_from_transcript(path) == 10.0
            with open(path, 'a') as f:
                f.write(json.dumps(msg)[25:] + '\n')
            assert statusline.calculate_metered_cost_from_transcript(path) == 20.0
            replacement = tmp_path / 'replacement.jsonl'
            replacement.write_text(json.dumps(msg) + '\n')
            replacement.replace(path)
            assert statusline.calculate_metered_cost_from_transcript(path) == 10.0
            # Same inode and byte length must not preserve stale metered totals.
            stamp = path.stat().st_mtime_ns
            msg['message']['usage']['input_tokens'] = 2000000
            path.write_text(json.dumps(msg) + '\n')
            os.utime(path, ns=(stamp + 1000000, stamp + 1000000))
            assert statusline.calculate_metered_cost_from_transcript(path) == 20.0

    def test_missing_transcript_returns_none(self, tmp_path):
        assert statusline.calculate_metered_cost_from_transcript(None) is None
        assert statusline.calculate_metered_cost_from_transcript(str(tmp_path / 'nope.jsonl')) is None


class TestMeteredCostFromMessages:
    """5h ブロック窓の従量コスト (_metered_cost_from_messages)"""

    @staticmethod
    def _entry(model, usage, uuid=None, request_id=None):
        return {'type': 'assistant', 'model': model, 'usage': usage,
                'uuid': uuid, 'requestId': request_id}

    def test_sums_only_metered(self):
        usage = {'input_tokens': 1_000_000, 'output_tokens': 0}
        messages = [
            self._entry('claude-fable-5', usage),       # $10.00
            self._entry('claude-opus-4-8', usage),      # 除外
            {'type': 'user'},
        ]
        assert abs(statusline._metered_cost_from_messages(messages) - 10.00) < 0.001

    def test_dedup(self):
        usage = {'input_tokens': 0, 'output_tokens': 1_000_000}
        msg = self._entry('claude-fable-5', usage, uuid='u1', request_id='r1')
        assert abs(statusline._metered_cost_from_messages([msg, msg]) - 50.00) < 0.001

    def test_tuple_form_and_empty(self):
        usage = {'input_tokens': 1_000_000, 'output_tokens': 0}
        messages = [(None, self._entry('claude-fable-5', usage))]
        assert abs(statusline._metered_cost_from_messages(messages) - 10.00) < 0.001
        assert statusline._metered_cost_from_messages(None) == 0
        assert statusline._metered_cost_from_messages([]) == 0


class TestMessageIdDedup:
    """1 つの API 応答が content block ごとに複数 JSONL 行へ複製される
    (entry uuid は行ごとに異なるが message.id と usage は同一)。
    dedup は message.id:requestId を第一キーにし、1 回だけ計上する。"""

    USAGE = {'input_tokens': 1_000_000, 'output_tokens': 0}

    @staticmethod
    def _line(uuid, msg_id='msg_01', request_id='req_01',
              model='claude-fable-5', usage=None, ts='2026-06-12T10:00:00Z'):
        return {'type': 'assistant', 'uuid': uuid, 'requestId': request_id,
                'timestamp': ts,
                'message': {'id': msg_id, 'model': model,
                            'usage': usage or TestMessageIdDedup.USAGE}}

    def test_metered_turn_cost_counts_response_once(self, tmp_path):
        # 同一応答が 3 行 (uuid 違い) → $10.00 を 1 回だけ
        lines = [
            {'type': 'user', 'message': {'content': 'やって'}},
            self._line('u1'), self._line('u2'), self._line('u3'),
        ]
        p = tmp_path / 't.jsonl'
        p.write_text('\n'.join(json.dumps(line) for line in lines))
        cost = statusline.calculate_metered_cost_from_transcript(str(p))
        assert abs(cost - 10.00) < 0.001

    def test_block_cost_counts_response_once(self):
        # load_all_messages_chronologically 形の entry dict (message_id を保持)
        entries = [
            {'type': 'assistant', 'model': 'claude-fable-5', 'usage': self.USAGE,
             'uuid': u, 'message_id': 'msg_01', 'requestId': 'req_01'}
            for u in ('u1', 'u2', 'u3')
        ]
        assert abs(statusline._metered_cost_from_messages(entries) - 10.00) < 0.001

    def test_uuid_fallback_without_message_id(self):
        # 旧 transcript / 旧キャッシュ: message_id 無し → uuid で従来どおり区別
        entries = [
            {'type': 'assistant', 'model': 'claude-fable-5', 'usage': self.USAGE,
             'uuid': u, 'requestId': 'req_01'}
            for u in ('u1', 'u2')
        ]
        assert abs(statusline._metered_cost_from_messages(entries) - 20.00) < 0.001

    def test_load_all_messages_carries_message_id(self, tmp_path):
        proj = tmp_path / 'projects' / 'p1'
        proj.mkdir(parents=True)
        (proj / 's.jsonl').write_text(json.dumps(self._line('u1')))
        msgs = statusline.load_all_messages_chronologically(
            transcript_files=[proj / 's.jsonl'])
        assert msgs[0]['message_id'] == 'msg_01'


class TestAdvisorIterations:
    """usage.iterations: flat は message 型の合計と一致。advisor_message のみ
    flat に含まれず、_INCLUDE_ADVISOR_ITERATIONS=False の間はコスト不算入。"""

    @staticmethod
    def _usage_with_advisor(flat_in=100, flat_out=50):
        return {
            'input_tokens': flat_in, 'output_tokens': flat_out,
            'iterations': [
                {'type': 'message', 'input_tokens': flat_in,
                 'output_tokens': flat_out},
                {'type': 'advisor_message', 'model': 'claude-opus-4-8',
                 'input_tokens': 1_000_000, 'output_tokens': 0},
            ],
        }

    def test_advisor_extracted(self):
        advisors = statusline._advisor_iterations(self._usage_with_advisor())
        assert len(advisors) == 1
        assert advisors[0]['model'] == 'claude-opus-4-8'

    def test_invariant_guard_returns_empty(self):
        # flat != sum(message型) → 将来 CC が advisor を畳み込んだ形。空を返す
        usage = self._usage_with_advisor()
        usage['input_tokens'] = 999  # 不変条件を壊す
        assert statusline._advisor_iterations(usage) == []

    def test_no_iterations(self):
        assert statusline._advisor_iterations({'input_tokens': 1}) == []
        assert statusline._advisor_iterations({'iterations': None}) == []

    def test_excluded_from_cost_by_default(self):
        usage = self._usage_with_advisor(flat_in=1_000_000, flat_out=0)
        usage['iterations'][0]['input_tokens'] = 1_000_000
        cost = statusline._metered_usage_cost('claude-fable-5', usage)
        assert abs(cost - 10.00) < 0.001  # flat 分のみ、advisor (opus $5) は不算入

    def test_included_when_flag_on(self, monkeypatch):
        monkeypatch.setattr(statusline, '_INCLUDE_ADVISOR_ITERATIONS', True)
        usage = self._usage_with_advisor(flat_in=1_000_000, flat_out=0)
        usage['iterations'][0]['input_tokens'] = 1_000_000
        cost = statusline._metered_usage_cost('claude-fable-5', usage)
        assert abs(cost - 15.00) < 0.001  # fable $10 + advisor opus $5 (自身の単価)


class TestErrorCount:
    """⚠️ は isApiErrorMessage (本物の API エラー) のみ。
    自動リトライされた system/api_error や旧 type=='error' は数えない。"""

    def _count(self, tmp_path, entries):
        p = tmp_path / 't.jsonl'
        # Claude Code ends every JSONL line with a newline; a line without one
        # is still being written and is picked up on a later run
        p.write_text(''.join(json.dumps(e) + '\n' for e in entries))
        with patch.object(statusline, '_get_transcript_stats_cache_file',
                          return_value=tmp_path / 'cache.json'):
            result = statusline.calculate_tokens_from_transcript(p)
        return result[2]  # error_count

    def test_api_error_message_counted(self, tmp_path):
        assert self._count(tmp_path, [
            {'type': 'assistant', 'isApiErrorMessage': True,
             'message': {'usage': {'input_tokens': 1, 'output_tokens': 1}}},
        ]) == 1

    def test_retried_system_api_error_not_counted(self, tmp_path):
        assert self._count(tmp_path, [
            {'type': 'system', 'subtype': 'api_error',
             'error': {'cause': {'code': 'ConnectionRefused'}}},
        ]) == 0

    def test_legacy_type_error_not_counted(self, tmp_path):
        assert self._count(tmp_path, [{'type': 'error'}]) == 0


class TestWeeklyLineMeteredCost:
    """Weekly 行の従量コスト表示 (get_weekly_line metered_cost)"""

    @staticmethod
    def _ratelimit(extra=None):
        rl = {'seven_day': {'utilization': 30,
                            'resets_at': (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()}}
        if extra:
            rl['extra_usage'] = extra
        return rl

    def test_cost_appears_before_ext(self):
        """窓別コストは整数表示 (船長裁定: 1ターン以外は小数点不要)"""
        line = statusline.get_weekly_line(
            self._ratelimit(extra={'is_enabled': True, 'used_credits': 1150, 'monthly_limit': 5000}),
            metered_cost=34.20)
        plain = statusline.strip_ansi(line)
        assert '$34' in plain
        assert '$34.20' not in plain
        assert plain.index('$34') < plain.index('Ext:')

    def test_no_cost_when_none_or_zero(self):
        plain_none = statusline.strip_ansi(statusline.get_weekly_line(self._ratelimit(), metered_cost=None))
        plain_zero = statusline.strip_ansi(statusline.get_weekly_line(self._ratelimit(), metered_cost=0))
        assert '$' not in plain_none
        assert '$' not in plain_zero


# ============================================
# Test Group 7: Formatter smoke tests
# ============================================


class TestFormatters:
    @staticmethod
    def _make_full_ctx():
        return {
            'model': 'Claude Sonnet 4.6',
            'git_branch': 'main',
            'modified_files': 1,
            'untracked_files': 0,
            'current_dir': 'project',
            'active_files': 2,
            'total_messages': 100,
            'lines_added': 20,
            'lines_removed': 5,
            'error_count': 0,
            'task_status': None,
            'session_cost': 2.50,
            'compact_tokens': 80000,
            'compaction_threshold': 160000,
            'percentage': 50,
            'cache_ratio': 85,
            'session_duration': '1h30m',
            'block_progress': 30,
            'session_time_info': None,
            'burn_line': None,
            'burn_timeline': [1000, 2000, 500, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
            'block_tokens': 50000,
            'weekly_line': 'Weekly: [40%]',
            'weekly_timeline': None,
            'ratelimit_data': None,
            'api_session_range': ('10am', '3pm'),
            'five_hour_utilization': 30,
            'session_duration_seconds': 5400,
            'show_line1': True,
            'show_line2': True,
            'show_line3': True,
            'show_line4': True,
            'show_schedule': False,
            'exceeds_200k': False,
            'context_size': 200000,
            'percentage_of_full_context': 50,
        }

    def test_format_output_full(self):
        ctx = self._make_full_ctx()
        lines = statusline.format_output_full(ctx, terminal_width=80)
        assert isinstance(lines, list)
        assert len(lines) == 4
        for line in lines:
            assert len(statusline.strip_ansi(line)) > 0

    def _make_metered_ctx(self):
        ctx = self._make_full_ctx()
        ctx.update({
            'model': 'Fable 5',
            'metered': True,
            'metered_cost': 8.09,
            'block_metered_cost': 455.0,
            'weekly_metered_cost': 1982.0,
            'extra_usage': {'is_enabled': True, 'used_credits': 1150, 'monthly_limit': 5000},
        })
        return ctx

    def test_turn_cost_visible_in_every_size_case(self):
        """ターン金額が全サイズケースで見えること (2026-06-11 船長指摘: 雑にやらない)"""
        ctx = self._make_metered_ctx()
        # full: 広い幅 (Ext あり)
        line1 = statusline.strip_ansi(statusline.format_output_full(ctx, terminal_width=200)[0])
        assert '$8.09' in line1 and 'Ext' in line1
        # full: 狭い幅 (Ext は落ちても金額は残る)
        line1 = statusline.strip_ansi(statusline.format_output_full(ctx, terminal_width=62)[0])
        assert '$8.09' in line1
        # compact
        line1 = statusline.strip_ansi(statusline.format_output_compact(ctx)[0])
        assert '$8.09' in line1
        # tight
        line1 = statusline.strip_ansi(statusline.format_output_tight(ctx)[0])
        assert '$8.09' in line1
        # minimal (幅が許すとき)
        line = statusline.strip_ansi(statusline.format_output_minimal(ctx, terminal_width=80)[0])
        assert '$8.09' in line

    def test_format_output_compact(self):
        ctx = self._make_full_ctx()
        lines = statusline.format_output_compact(ctx)
        assert isinstance(lines, list)
        assert len(lines) == 4
        for line in lines:
            assert len(statusline.strip_ansi(line)) > 0

    def test_format_output_tight(self):
        ctx = self._make_full_ctx()
        lines = statusline.format_output_tight(ctx)
        assert isinstance(lines, list)
        assert len(lines) == 4
        for line in lines:
            assert len(statusline.strip_ansi(line)) > 0

    def test_format_output_minimal(self):
        ctx = self._make_full_ctx()
        lines = statusline.format_output_minimal(ctx, terminal_width=40)
        assert isinstance(lines, list)
        assert len(lines) == 1
        assert len(statusline.strip_ansi(lines[0])) > 0


# ============================================
# Test Group 8: calculate_tokens_from_jsonl_with_dedup()
# ============================================


class TestCalculateTokensFromJsonlWithDedup:
    def _write_jsonl(self, path, messages):
        with open(path, 'w') as f:
            for msg in messages:
                f.write(json.dumps(msg) + '\n')

    def test_normal_assistant_messages(self, tmp_path):
        transcript = tmp_path / 'session.jsonl'
        start = datetime(2026, 3, 1, 10, 0, 0, tzinfo=timezone.utc)
        msgs = [
            {
                'type': 'assistant',
                'timestamp': (start + timedelta(minutes=5)).isoformat(),
                'uuid': 'msg-1',
                'requestId': 'req-1',
                'usage': {
                    'input_tokens': 1000,
                    'output_tokens': 500,
                    'cache_creation_input_tokens': 0,
                    'cache_read_input_tokens': 0,
                },
            },
            {
                'type': 'assistant',
                'timestamp': (start + timedelta(minutes=10)).isoformat(),
                'uuid': 'msg-2',
                'requestId': 'req-2',
                'usage': {
                    'input_tokens': 2000,
                    'output_tokens': 1000,
                    'cache_creation_input_tokens': 0,
                    'cache_read_input_tokens': 0,
                },
            },
        ]
        self._write_jsonl(transcript, msgs)
        result = statusline.calculate_tokens_from_jsonl_with_dedup(
            transcript, start, 18000  # 5h
        )
        assert result is not None
        assert result['total_tokens'] == 4500  # 1000+500+2000+1000
        assert result['assistant_messages'] == 2

    def test_duplicate_uuid_requestid(self, tmp_path):
        transcript = tmp_path / 'session.jsonl'
        start = datetime(2026, 3, 1, 10, 0, 0, tzinfo=timezone.utc)
        msg = {
            'type': 'assistant',
            'timestamp': (start + timedelta(minutes=5)).isoformat(),
            'uuid': 'msg-dup',
            'requestId': 'req-dup',
            'usage': {
                'input_tokens': 1000,
                'output_tokens': 500,
                'cache_creation_input_tokens': 0,
                'cache_read_input_tokens': 0,
            },
        }
        self._write_jsonl(transcript, [msg, msg, msg])  # 3 copies
        result = statusline.calculate_tokens_from_jsonl_with_dedup(
            transcript, start, 18000
        )
        assert result is not None
        assert result['total_tokens'] == 1500  # only 1 counted
        assert result['skipped_duplicates'] == 2

    def test_outside_time_window(self, tmp_path):
        transcript = tmp_path / 'session.jsonl'
        start = datetime(2026, 3, 1, 10, 0, 0, tzinfo=timezone.utc)
        msg = {
            'type': 'assistant',
            'timestamp': (start - timedelta(hours=2)).isoformat(),  # before window
            'uuid': 'msg-old',
            'requestId': 'req-old',
            'usage': {
                'input_tokens': 9999,
                'output_tokens': 9999,
                'cache_creation_input_tokens': 0,
                'cache_read_input_tokens': 0,
            },
        }
        self._write_jsonl(transcript, [msg])
        result = statusline.calculate_tokens_from_jsonl_with_dedup(
            transcript, start, 18000
        )
        assert result is not None
        assert result['total_tokens'] == 0

    def test_empty_file(self, tmp_path):
        transcript = tmp_path / 'session.jsonl'
        transcript.write_text('')
        result = statusline.calculate_tokens_from_jsonl_with_dedup(
            transcript, datetime(2026, 3, 1, 10, 0, 0, tzinfo=timezone.utc), 18000
        )
        assert result is not None
        assert result['total_tokens'] == 0
        assert result['total_messages'] == 0


# ============================================
# Test Group 9: find_session_transcript()
# ============================================


class TestFindSessionTranscript:
    def test_none_session_id(self):
        assert statusline.find_session_transcript(None) is None

    def test_existing_session(self, tmp_path):
        projects_dir = tmp_path / '.claude' / 'projects' / 'test-project'
        projects_dir.mkdir(parents=True)
        transcript = projects_dir / 'abc-123.jsonl'
        transcript.write_text('{"type":"user"}\n')

        with patch.object(Path, 'home', return_value=tmp_path):
            result = statusline.find_session_transcript('abc-123')
        assert result is not None
        assert result.name == 'abc-123.jsonl'

    def test_nonexistent_session(self, tmp_path):
        projects_dir = tmp_path / '.claude' / 'projects' / 'test-project'
        projects_dir.mkdir(parents=True)

        with patch.object(Path, 'home', return_value=tmp_path):
            result = statusline.find_session_transcript('nonexistent-id')
        assert result is None


# ============================================
# Test Group 10: format_schedule_line()
# ============================================


class TestFormatScheduleLine:
    def test_normal_event(self):
        event = {
            'time': '14:00',
            'summary': 'Meeting\x1b]0;title\x1b\\\x1b[2J\nnext\tline\x07\u2028',
            'minutes_until': 30,
            'is_all_day': False,
        }
        result = statusline.format_schedule_line(event, 60)
        assert result is not None
        clean = statusline.strip_ansi(result)
        assert '14:00' in clean
        assert 'Meeting' in clean
        assert '30m' in clean
        assert 'Meeting next line' in clean
        assert not any(c in clean for c in ('\x1b', '\x07', '\n', '\t', '\u2028'))
        assert 'title' not in clean

    def test_narrow_width_truncates(self):
        event = {
            'time': '14:00',
            'summary': 'Very Long Meeting Summary That Exceeds Width',
            'minutes_until': 30,
            'is_all_day': False,
        }
        result = statusline.format_schedule_line(event, 30)
        assert result is not None
        clean = statusline.strip_ansi(result)
        # Should be truncated to fit
        assert len(clean) <= 35  # some margin for emoji width

    def test_cjk_summary(self):
        event = {
            'time': '14:00',
            'summary': '\u30df\u30fc\u30c6\u30a3\u30f3\u30b0\u306e\u4e88\u5b9a\u304c\u3042\u308a\u307e\u3059',
            'minutes_until': 60,
            'is_all_day': False,
        }
        result = statusline.format_schedule_line(event, 40)
        assert result is not None
        # Just verify it doesn't crash with CJK


# ============================================
# Test Group 11: format_agent_line() / get_dead_agents()
# ============================================


class TestAgentFunctions:
    def test_format_agent_line(self):
        ctx = {
            'model': 'Claude Sonnet 4.6',
            'total_messages': 25,
            'percentage': 40,
            'session_cost': 0.50,
        }
        result = statusline.format_agent_line(ctx, 'researcher')
        clean = statusline.strip_ansi(result)
        assert 'researcher' in clean
        assert 'Sonnet 4.6' in clean

    def test_get_dead_agents_with_file(self, tmp_path, monkeypatch):
        dead_file = tmp_path / 'tproj-dead-agents'
        monkeypatch.setattr(statusline, 'DEAD_AGENTS_FILE', dead_file)
        assert statusline.get_dead_agents() == []
        dead_file.write_text('agent-1\x1b[2J\n\x1b]0;hidden\x07agent-2\n', encoding='utf-8')
        dead_file.chmod(0o600)
        assert statusline.get_dead_agents() == ['agent-1', 'agent-2']

    def test_get_dead_agents_rejects_untrusted_files(self, tmp_path, monkeypatch):
        dead_file = tmp_path / 'tproj-dead-agents'
        monkeypatch.setattr(statusline, 'DEAD_AGENTS_FILE', dead_file)
        target = tmp_path / 'private-data'
        target.write_text('do not read', encoding='utf-8')
        dead_file.symlink_to(target)
        assert statusline.get_dead_agents() == []
        dead_file.unlink()
        dead_file.mkdir()
        assert statusline.get_dead_agents() == []
        dead_file.rmdir()
        if hasattr(os, 'mkfifo'):
            os.mkfifo(dead_file)
            assert statusline.get_dead_agents() == []
            dead_file.unlink()
        dead_file.write_bytes(b'x' * (statusline.DEAD_AGENTS_MAX_BYTES + 1))
        assert statusline.get_dead_agents() == []
        dead_file.write_text('agent', encoding='utf-8')
        dead_file.chmod(0o666)
        assert statusline.get_dead_agents() == []
        dead_file.chmod(0o600)
        if hasattr(os, 'geteuid'):
            monkeypatch.setattr(statusline.os, 'geteuid', lambda: target.stat().st_uid + 1)
            assert statusline.get_dead_agents() == []


# ============================================
# Test Group 12: E2E smoke additions
# ============================================


class TestSmokeExtended:
    """Extended smoke tests with realistic input data."""

    _run = staticmethod(_run_statusline)

    def test_full_input_with_ratelimit(self):
        data = json.dumps({
            "session_id": "test-full",
            "transcript_path": "/tmp/nonexistent.jsonl",
            "cwd": "/tmp/project",
            "model": {"id": "claude-opus-4-6", "display_name": "Opus 4.6"},
            "workspace": {"current_dir": "/tmp/project", "project_dir": "/tmp", "added_dirs": []},
            "version": "2.2.0",
            "output_style": {"name": "default"},
            "cost": {
                "total_cost_usd": 1.5,
                "total_duration_ms": 360000,
                "total_api_duration_ms": 120000,
                "total_lines_added": 50,
                "total_lines_removed": 10,
            },
            "context_window": {
                "total_input_tokens": 50000,
                "total_output_tokens": 20000,
                "context_window_size": 200000,
                "current_usage": {
                    "input_tokens": 60000,
                    "output_tokens": 20000,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                },
                "used_percentage": 40,
                "remaining_percentage": 60,
            },
            "ratelimit": {
                "five_hour": {
                    "utilization": 25,
                    "resets_at": "2026-03-02T15:00:00+00:00",
                },
                "seven_day": {
                    "utilization": 40,
                    "resets_at": "2026-03-08T00:00:00+00:00",
                },
            },
            "exceeds_200k_tokens": False,
        })
        result = self._run(data)
        assert result.returncode == 0
        lines = result.stdout.strip().split('\n')
        assert len(lines) >= 4, f"Expected >= 4 lines, got {len(lines)}: {result.stdout!r}"

    def test_show_simple(self):
        data = json.dumps({
            "model": {"display_name": "Sonnet 4.6"},
            "context_window": {
                "context_window_size": 200000,
                "used_percentage": 30,
            },
        })
        result = _run_statusline(data, '--show', 'simple')
        assert result.returncode == 0
        lines = result.stdout.strip().split('\n')
        assert len(lines) <= 2, f"Simple mode should be <= 2 lines, got {len(lines)}"

    def test_show_specific_lines(self):
        data = json.dumps({
            "model": {"display_name": "Opus 4.6"},
            "context_window": {
                "context_window_size": 200000,
                "used_percentage": 50,
            },
        })
        result = _run_statusline(data, '--show', '1,2')
        assert result.returncode == 0
        lines = result.stdout.strip().split('\n')
        assert len(lines) <= 2, f"--show 1,2 should be <= 2 lines, got {len(lines)}"


class TestCompanionForwarding:
    def test_forwarding_is_bounded_and_uses_original_payload(self, tmp_path, monkeypatch):
        executable = tmp_path / 'CCStatusBar'
        executable.touch()
        monkeypatch.setattr(statusline, 'CCSTATUSBAR_BIN', executable)
        monkeypatch.setattr(statusline, 'CCSTATUSBAR_APP_SUPPORT', tmp_path)
        payload = '{"model": {"display_name": "日本語"}}'
        with patch.object(statusline.subprocess, 'run') as run:
            statusline._forward_to_ccstatusbar(payload)
            run.assert_not_called()  # older companion without capability marker
            (tmp_path / 'keepwarm.json').write_text('{}', encoding='utf-8')
            statusline._forward_to_ccstatusbar(payload)
            assert run.call_args.args[0] == [str(executable), 'statusline']
            assert run.call_args.kwargs['input'] == payload.encode('utf-8')
            assert run.call_args.kwargs['timeout'] == statusline.CCSTATUSBAR_FORWARD_TIMEOUT

    def test_stalled_companion_does_not_block_or_leave_child(self, tmp_path, monkeypatch):
        # Run only a test-owned process: it never reads stdin, so the old pipe
        # write deadlocks once the payload exceeds the pipe capacity.
        executable = tmp_path / 'CCStatusBar'
        executable.touch()
        (tmp_path / 'keepwarm.json').write_text('{}', encoding='utf-8')
        monkeypatch.setattr(statusline, 'CCSTATUSBAR_BIN', executable)
        monkeypatch.setattr(statusline, 'CCSTATUSBAR_APP_SUPPORT', tmp_path)
        real_popen = subprocess.Popen
        children = []

        def stalled_child(*args, **kwargs):
            child = real_popen([sys.executable, '-c', 'import time; time.sleep(30)'], **kwargs)
            children.append(child)
            return child

        monkeypatch.setattr(statusline.subprocess, 'Popen', stalled_child)
        try:
            started = time.monotonic()
            statusline._forward_to_ccstatusbar('x' * 1_048_576)
            assert time.monotonic() - started < 3
            assert len(children) == 1
            assert children[0].poll() is not None
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=3)


class TestKeepWarm:
    """Optional prompt-cache keep-alive: poke an idle session just before the cache goes cold."""

    NOW = 1_800_000_000.0

    @staticmethod
    def _entry(kind, text=None, stop=None, ts="2027-01-15T08:00:00Z"):
        message = {}
        if text is not None:
            message["content"] = text
        if stop is not None:
            message["stop_reason"] = stop
        return {"type": kind, "timestamp": ts, "message": message}

    def test_idle_after_end_turn_and_keep_alive_does_not_count_as_activity(self):
        entries = [
            self._entry("user", "fix the bug", ts="2027-01-15T08:00:00Z"),
            self._entry("assistant", stop="end_turn"),
            self._entry("user", statusline.KEEP_WARM_TEXT, ts="2027-01-15T09:00:00Z"),
            self._entry("assistant", stop="end_turn"),
        ]
        idle, last_prompt_at = statusline.transcript_idle_state(entries)
        assert idle is True
        assert last_prompt_at == datetime(2027, 1, 15, 8, 0, tzinfo=timezone.utc).timestamp()

    def test_pending_tool_call_is_not_idle(self):
        entries = [self._entry("user", "go"), self._entry("assistant", stop="tool_use")]
        assert statusline.transcript_idle_state(entries)[0] is False

    def test_pokes_only_in_the_lead_window_and_within_the_hours(self):
        cache = {"warm": True, "expires_at": self.NOW + 60}
        recent = self.NOW - 3600
        assert statusline.should_keep_warm(cache, True, recent, 6, self.NOW) is True
        # too early
        early = {"warm": True, "expires_at": self.NOW + 600}
        assert statusline.should_keep_warm(early, True, recent, 6, self.NOW) is False
        # window over
        assert statusline.should_keep_warm(cache, True, self.NOW - 7 * 3600, 6, self.NOW) is False
        # off, busy, or cold
        assert statusline.should_keep_warm(cache, True, recent, 0, self.NOW) is False
        assert statusline.should_keep_warm(cache, False, recent, 6, self.NOW) is False
        assert statusline.should_keep_warm({"warm": False, "expires_at": self.NOW + 60}, True, recent, 6, self.NOW) is False

    def test_claim_is_once_per_expiry(self, tmp_path, monkeypatch):
        monkeypatch.setattr(statusline.Path, "home", lambda: tmp_path)
        assert statusline.claim_keep_warm("s1", self.NOW + 60) is True
        assert statusline.claim_keep_warm("s1", self.NOW + 60) is False
        assert statusline.claim_keep_warm("s1", self.NOW + 3660) is True


class TestRetiredPackageInstall:
    def test_pip_and_brew_builds_are_retired(self):
        assert statusline.is_retired_package_install('/usr/lib/python3.12/site-packages/statusline.py')
        assert statusline.is_retired_package_install('/opt/homebrew/Cellar/ccsl/1.0.32/libexec/statusline.py')

    def test_curl_and_source_installs_are_not(self, tmp_path):
        assert not statusline.is_retired_package_install(tmp_path / '.claude' / 'statusline.py')


class TestKeepWarmTarget:
    def test_tmux_wins_over_iterm(self):
        env = {"TMUX": "/tmp/tmux-501/default,1,0", "TMUX_PANE": "%4",
               "ITERM_SESSION_ID": "w0t0p0:ABC-123"}
        assert statusline.keep_warm_target(env) == ("tmux", "%4")

    def test_iterm_uses_session_uuid(self):
        env = {"ITERM_SESSION_ID": "w0t0p0:ABC-123"}
        assert statusline.keep_warm_target(env) == ("iterm", "ABC-123")

    def test_other_terminals_are_skipped(self):
        assert statusline.keep_warm_target({"TERM_PROGRAM": "ghostty"}) is None

    def test_iterm_screen_uses_carriage_returns(self):
        screen = "⏺ ok \r✻ Churned for 2s \r❯  \r  ⏵⏵ auto mode on "
        result = MagicMock(stdout=screen)
        with patch.object(statusline.subprocess, "run", return_value=result):
            assert statusline._composer_is_empty(("iterm", "ABC-123")) is True

    def test_latest_composer_with_draft_rejects_old_empty_prompt(self):
        screen = "❯\n⏺ ok\n❯ draft message\n  ⏵⏵ auto mode on"
        with patch.object(statusline, "_read_screen", return_value=screen):
            assert statusline._composer_is_empty(("tmux", "%4")) is False

    def test_latest_empty_composer_allows_poke(self):
        screen = "❯ previous message\n⏺ ok\n❯  \n  ⏵⏵ auto mode on"
        with patch.object(statusline, "_read_screen", return_value=screen):
            assert statusline._composer_is_empty(("tmux", "%4")) is True

    def test_draft_does_not_claim_or_send_keep_warm(self, tmp_path, monkeypatch):
        transcript = tmp_path / "transcript.jsonl"
        entries = [TestKeepWarm._entry("user", "hello"),
                   TestKeepWarm._entry("assistant", stop="end_turn")]
        transcript.write_text("\n".join(json.dumps(entry) for entry in entries))
        now = datetime(2027, 1, 15, 8, 30, tzinfo=timezone.utc).timestamp()
        monkeypatch.setenv("CCSL_KEEP_WARM_HOURS", "4")
        data = {"session_id": "test", "transcript_path": str(transcript),
                "prompt_cache": {"warm": True, "expires_at": now + 60}}
        with patch.object(statusline.time, "time", return_value=now), \
                patch.object(statusline, "keep_warm_target", return_value=("tmux", "%4")), \
                patch.object(statusline, "ccstatusbar_owns_keep_warm", return_value=False), \
                patch.object(statusline, "_read_screen", return_value="❯\n⏺ ok\n❯ draft"), \
                patch.object(statusline, "claim_keep_warm", return_value=True) as claim, \
                patch.object(statusline, "_type_line") as send:
            statusline.maybe_keep_warm(data)
        claim.assert_not_called()
        send.assert_not_called()

    def test_iterm_typing_goes_through_osascript(self):
        with patch.object(statusline.subprocess, "Popen") as popen:
            statusline._type_line(("iterm", "ABC-123"), 'Reply with just "ok".')
        cmd = popen.call_args[0][0]
        assert cmd[0] == "osascript" and cmd[-2:] == ["ABC-123", 'Reply with just "ok".']


class TestFastModePricing:
    """Fast mode bills to usage credits at 2x: Opus 5.5 $8/$40, Opus 5 / 4.8 $10/$50."""

    def test_fast_rates(self):
        cost = statusline.calculate_cost(1_000_000, 1_000_000, 0, 0, model_name="claude-opus-5-5", fast=True)
        assert abs(cost - 48.00) < 1e-9
        cost = statusline.calculate_cost(1_000_000, 1_000_000, 0, 0, model_name="claude-opus-5", fast=True)
        assert abs(cost - 60.00) < 1e-9
        cost = statusline.calculate_cost(1_000_000, 1_000_000, 0, 0, model_name="claude-opus-4-8", fast=True)
        assert abs(cost - 60.00) < 1e-9

    def test_fast_opus_turn_is_metered(self):
        fast = {'input_tokens': 1_000_000, 'output_tokens': 0, 'speed': 'fast'}
        standard = dict(fast, speed='standard')
        assert abs(statusline._metered_usage_cost('claude-opus-5-5', fast) - 8.00) < 1e-9
        assert statusline._metered_usage_cost('claude-opus-5-5', standard) == 0.0


class TestPerformanceGuards:
    """Load regressions that correctness tests can't see (2026-09-23 incident:
    every run re-parsed transcripts of up to 363MB, and sessions with and
    without rate_limits evicted each other's 5-hour cache, so a rebuild ran
    nonstop). Asserts on work done, not wall-clock time, so CI stays stable."""

    USER = '{"type":"user","timestamp":"2026-02-26T05:00:00Z"}\n'

    def test_repeat_runs_across_sessions_parse_nothing_new(self, tmp_path):
        transcripts = []
        for name in ('a', 'b', 'c'):
            t = tmp_path / f'{name}.jsonl'
            t.write_text(self.USER * 5000)
            transcripts.append(t)
        with patch.object(statusline.Path, 'home', return_value=tmp_path):
            for t in transcripts:
                statusline.calculate_tokens_from_transcript(t)
            with patch.object(statusline, '_apply_transcript_entry') as apply:
                for _ in range(3):
                    for t in transcripts:
                        statusline.calculate_tokens_from_transcript(t)
        assert apply.call_count == 0

    def test_sessions_in_different_windows_do_not_evict_each_other(self, tmp_path):
        from datetime import datetime as _dt
        window = _dt(2026, 9, 23, 15, 40)
        helper = TestBlockStatsCache()
        with patch.object(statusline.Path, 'home', return_value=tmp_path):
            for api_start in (window, None):
                data = helper._make_cache_data(age=5)
                data['api_block_start_utc'] = statusline._serialize_datetime(api_start) if api_start else None
                cache = statusline._get_block_stats_cache_file(api_start)
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_text(json.dumps(data))
            with patch.object(statusline, '_get_transcript_fingerprint',
                              return_value=(helper.FAKE_FINGERPRINT, [])), \
                 patch.object(statusline, '_refresh_block_cache_in_background') as refresh, \
                 patch.object(statusline, 'load_all_messages_chronologically') as load:
                for _ in range(5):
                    for api_start in (window, None):
                        bs, _cb = statusline._get_cached_block_data('s', api_start)
                        assert bs is not None
        load.assert_not_called()
        refresh.assert_not_called()

    def test_weekly_cold_miss_scans_in_background(self, tmp_path):
        with patch.object(statusline, '_get_weekly_timeline_cache_file',
                          return_value=tmp_path / 'weekly.json'), \
             patch.object(statusline, '_run_detached') as detached, \
             patch.object(statusline, '_scan_weekly_timeline') as scan:
            timeline, cost = statusline.generate_weekly_timeline(
                {'seven_day': {'resets_at': '2026-09-27T01:00:00+00:00'}})
        scan.assert_not_called()
        detached.assert_called_once()
        assert timeline == [0] * 20 and cost == 0.0


class TestEndToEndLoad:
    """Run the real statusline.py the way Claude Code does — several sessions
    with large, growing transcripts, redrawing in turn — and fail when a
    redraw costs about as much as a cold start, or when steady-state redraws
    keep starting background rebuilds (2026-09-23 incident). Relative and
    count checks only, so shared CI runners don't make it flaky."""

    SESSIONS = 4
    # JSON parsing cost scales with line count, so many small lines make a
    # re-parse expensive while keeping the fixture small (~6MB per session).
    # They are older than the 7-day window, so only the transcript stats
    # read them; a few recent turns feed the 5-hour and weekly views.
    OLD_LINES = 60000
    RECENT_LINES = 200

    def _line(self, sid, i, ts):
        return json.dumps({
            'type': 'assistant', 'sessionId': sid, 'uuid': f'{sid}-{i}',
            'requestId': f'req-{sid}-{i}', 'timestamp': ts,
            'message': {'id': f'msg-{sid}-{i}',
                        'model': 'claude-fable-5-1' if int(sid[-1]) % 2 else 'claude-opus-5-5',
                        'content': [{'type': 'text', 'text': 'ok'}],
                        'usage': {'input_tokens': 10, 'output_tokens': 20,
                                  'cache_creation_input_tokens': 0,
                                  'cache_read_input_tokens': 1000,
                                  'speed': 'standard' if int(sid[-1]) % 2 else 'fast'}},
        }) + '\n'

    def _setup(self, tmp_path):
        home = tmp_path / 'home'
        project = home / '.claude' / 'projects' / 'p'
        project.mkdir(parents=True)
        now = datetime.now(timezone.utc)
        sessions = []
        for n in range(self.SESSIONS):
            sid = f'sess{n}'
            path = project / f'{sid}.jsonl'
            old = (now - timedelta(days=30)).isoformat().replace('+00:00', 'Z')
            with open(path, 'w') as f:
                f.write(('{"type":"user","sessionId":"%s","timestamp":"%s"}\n' % (sid, old)) * self.OLD_LINES)
                for i in range(self.RECENT_LINES):
                    ts = (now - timedelta(minutes=60) + timedelta(seconds=i * 10)).isoformat()
                    f.write(self._line(sid, i, ts.replace('+00:00', 'Z')))
            stdin = {'session_id': sid, 'transcript_path': str(path),
                     'model': {'id': 'claude-fable-5-1' if n % 2 else 'claude-opus-5-5',
                               'display_name': 'Fable 5.1' if n % 2 else 'Opus 5.5'},
                     'fast_mode': n % 2 == 0,
                     'workspace': {'current_dir': str(tmp_path)}, 'cwd': str(tmp_path)}
            if n % 2 == 0:  # half the sessions haven't received rate_limits yet
                stdin['rate_limits'] = {
                    'five_hour': {'used_percentage': 30,
                                  'resets_at': (now + timedelta(hours=2)).isoformat()},
                    'seven_day': {'used_percentage': 20,
                                  'resets_at': (now + timedelta(days=3)).isoformat()}}
            sessions.append((sid, path, json.dumps(stdin)))
        env = {k: v for k, v in os.environ.items() if k not in ('TMUX', 'TMUX_PANE', 'ITERM_SESSION_ID')}
        env.update(HOME=str(home), STATUSLINE_AUTO_UPDATE='0', COLUMNS='120', LINES='40',
                   STATUSLINE_CCSTATUSBAR_BIN=str(tmp_path / 'none'))
        env.pop('CCSL_KEEP_WARM_HOURS', None)
        return home, sessions, env

    def _redraw(self, stdin, env):
        start = time.perf_counter()
        result = _run_statusline(stdin, '--show', 'all', env=env, timeout=60)
        elapsed = time.perf_counter() - start
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip(), 'a failed render must not count as a fast redraw'
        return elapsed

    @staticmethod
    def _locks(home):
        return sorted((home / '.claude').glob('*.lock'))

    def _wait_for_background(self, home, limit=60):
        deadline = time.time() + limit
        while self._locks(home) and time.time() < deadline:
            time.sleep(0.2)
        assert not self._locks(home), 'a background rebuild never finished'

    def test_redraws_stay_cheap_and_quiet(self, tmp_path):
        home, sessions, env = self._setup(tmp_path)

        cold = [self._redraw(stdin, env) for _sid, _path, stdin in sessions]
        self._wait_for_background(home)

        started = []
        warm = []
        for round_ in range(3):
            for sid, path, stdin in sessions:
                with open(path, 'a') as f:  # the session keeps talking
                    f.write(self._line(sid, 100000 + round_, datetime.now(timezone.utc)
                                       .isoformat().replace('+00:00', 'Z')))
                warm.append(self._redraw(stdin, env))
                started.extend(self._locks(home))

        # medians, so one slow CI tick can't decide it
        assert sorted(warm)[len(warm) // 2] < sorted(cold)[len(cold) // 2] / 2, \
            f'redraws cost like cold starts: cold={cold} warm={warm}'
        assert not started, f'steady-state redraws started background rebuilds: {started}'
