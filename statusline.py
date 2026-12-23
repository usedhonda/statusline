#!/usr/bin/env python3

import os as _os, sys as _sys  # noqa: E401, E402 — must run before any open() call
_os.environ.setdefault('PYTHONUTF8', '1')
if hasattr(_sys.stdout, 'reconfigure'):
    _sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    _sys.stderr.reconfigure(encoding='utf-8', errors='replace')

__version__ = "1.0.34"

# ============================================
# 📝 CONFIGURATION - Edit these values
# ============================================

# Display settings (True = show, False = hide)
SHOW_LINE1    = True   # [Opus 4.8] | 📁 project | 🌿 main M2  (従量モデルは + $コスト/Ext)
SHOW_LINE2    = True   # Context: 91.8K/200.0K ████████▒▒▒ 58%
SHOW_LINE3    = True   # Session: 1h15m/5h ███▒▒▒▒▒▒▒▒ 25%
SHOW_LINE4    = True   # Weekly: [64%] 32m, Extra: 7% $3.59/$50
SHOW_SCHEDULE = False  # 📅 Calendar swap (requires `gog`). Change to True to enable. Hooks auto-installed.

# Schedule settings (requires `gog` command)
SCHEDULE_SWAP_INTERVAL = 2    # Swap interval (seconds)
SCHEDULE_CACHE_TTL     = 60   # Cache time (seconds)

# ============================================
# Internal (don't edit below)
# ============================================
SCHEDULE_CACHE_FILE = None

# IMPORTS AND SYSTEM CODE

import json
import sys
import os
import subprocess
import argparse
import shutil
import re
import unicodedata
from pathlib import Path
from functools import lru_cache
from datetime import datetime, timedelta, timezone
import time
import hashlib
import stat

# CONSTANTS

# Block stats cache settings
BLOCK_STATS_CACHE_TTL = 30  # 30 seconds
BLOCK_STATS_STALE_MAX = 600  # serve a stale cache this long while it rebuilds
# A rebuild scans every recent transcript (hundreds of MB, seconds of CPU);
# live sessions change the fingerprint constantly, so cap how often it runs.
BLOCK_STATS_REFRESH_INTERVAL = 120
REFRESH_LOCK_MAX = 120  # a background rebuild lock older than this is abandoned

# Transcript stats cache settings


# Auto-update settings
AUTO_UPDATE_CHECK_TTL = 14400  # 4 hours
AUTO_UPDATE_CACHE_FILE = None
AUTO_UPDATE_LOCK_FILE = None
# stable only advances after CI passes on main (see .github/workflows/ci.yml)
AUTO_UPDATE_URL = "https://raw.githubusercontent.com/usedhonda/statusline/stable/statusline.py"
# CCStatusBar (macOS menu-bar companion) installs its CLI here; the side-channel
# below is a no-op when it isn't installed. Override with STATUSLINE_CCSTATUSBAR_BIN.
CCSTATUSBAR_APP_SUPPORT = Path.home() / "Library" / "Application Support" / "CCStatusBar"
CCSTATUSBAR_BIN = Path(os.environ.get("STATUSLINE_CCSTATUSBAR_BIN") or CCSTATUSBAR_APP_SUPPORT / "bin" / "CCStatusBar")
CCSTATUSBAR_FORWARD_TIMEOUT = 0.25

# Token compaction threshold - FALLBACK VALUE ONLY
# Dynamic value is now calculated from API: context_window_size * 0.8
# This constant is kept for backwards compatibility if API data is unavailable
COMPACTION_THRESHOLD = 200000 * 0.8  # 80% of 200K tokens (fallback). 1M context: 800K

# ========================================
# PROMPT CACHE KEEP-WARM (optional, off by default)
# ========================================
# Claude Code's prompt cache goes cold after its TTL (1h on a subscription). A
# session left idle for an hour then pays to re-cache its whole history on the
# next turn. With CCSL_KEEP_WARM_HOURS=N, a session that has been idle for less
# than N hours gets one tiny turn typed into its prompt (tmux pane, or iTerm2
# session via AppleScript) just before the cache expires, which reads the cache
# and resets the TTL. CCStatusBar, when running with keep-warm enabled, owns this
# instead (it can tell permission prompts from idle), so the status line then
# stays out of the way.
KEEP_WARM_MARKER = "[keep-alive]"
KEEP_WARM_TEXT = f'{KEEP_WARM_MARKER} Reply with just "ok". Do nothing else.'
KEEP_WARM_LEAD_SECONDS = 90
KEEP_WARM_TAIL_BYTES = 4 * 1024 * 1024


def keep_warm_hours():
    try:
        return max(0.0, float(os.environ.get("CCSL_KEEP_WARM_HOURS", "0") or 0))
    except ValueError:
        return 0.0


def _entry_time(entry):
    try:
        return datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _is_human_prompt(entry):
    if entry.get("type") != "user" or entry.get("isMeta"):
        return False
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return True
    return isinstance(content, list) and not any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content
    )


def _prompt_text(entry):
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b.get("text", "") for b in content if isinstance(b, dict))
    return ""


def transcript_idle_state(entries):
    """(idle, last_human_prompt_at) from transcript entries, oldest first.

    Idle means the conversation's last turn ended with Claude's final reply
    (`end_turn`); a pending tool call, permission prompt or unanswered prompt is
    not idle. Keep-alive prompts are skipped, so poking never extends the window.
    """
    idle = False
    last_prompt_at = None
    for entry in entries:
        kind = entry.get("type")
        if kind == "assistant":
            idle = (entry.get("message") or {}).get("stop_reason") == "end_turn"
        elif kind == "user":
            idle = False
            if _is_human_prompt(entry) and not _prompt_text(entry).lstrip().startswith(KEEP_WARM_MARKER):
                last_prompt_at = _entry_time(entry) or last_prompt_at
    return idle, last_prompt_at


def should_keep_warm(prompt_cache, idle, last_prompt_at, hours, now):
    """Pure decision: poke now so the cache is read just before it goes cold."""
    if hours <= 0 or not idle or last_prompt_at is None:
        return False
    if not isinstance(prompt_cache, dict) or not prompt_cache.get("warm"):
        return False
    expires_at = prompt_cache.get("expires_at")
    if not expires_at or not (0 < expires_at - now <= KEEP_WARM_LEAD_SECONDS):
        return False
    return now - last_prompt_at < hours * 3600


def ccstatusbar_owns_keep_warm():
    """CCStatusBar writes keepwarm.json while its keep-warm is on."""
    try:
        state = json.loads((CCSTATUSBAR_APP_SUPPORT / "keepwarm.json").read_text())
        if not state.get("enabled"):
            return False
        os.kill(int(state["pid"]), 0)
        return True
    except Exception:
        return False


def claim_keep_warm(session_id, expires_at):
    """One poke per (session, cache expiry), shared with CCStatusBar."""
    lock_dir = Path.home() / ".claude" / ".cache-poke"
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_dir / f"{session_id}-{int(expires_at)}", os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except OSError:
        return False
    for old in lock_dir.glob(f"{session_id}-*"):
        if old.name != f"{session_id}-{int(expires_at)}":
            try:
                old.unlink()
            except OSError:
                pass
    return True


# iTerm2 addresses a session by the UUID half of ITERM_SESSION_ID ("w0t0p0:UUID").
# argv 1 = session id; with argv 2 the text is typed (write text adds Enter),
# without it the screen contents are returned.
ITERM_POKE_SCRIPT = """
on run argv
  tell application id "com.googlecode.iterm2"
    repeat with w in windows
      repeat with t in tabs of w
        repeat with s in sessions of t
          if id of s is item 1 of argv then
            if (count of argv) > 1 then
              tell s to write text (item 2 of argv)
              return ""
            end if
            return contents of s
          end if
        end repeat
      end repeat
    end repeat
  end tell
  return ""
end run
"""


def keep_warm_target(env=None):
    """Which terminal surface this session lives in, if we can type into it.

    tmux wins over iTerm2: tmux inside iTerm2 sets both, and only tmux knows
    the pane. Terminals that can't read their screen back are left out, since
    typing blind could land in a half-written prompt or a permission dialog.
    """
    env = os.environ if env is None else env
    if env.get("TMUX") and env.get("TMUX_PANE"):
        return ("tmux", env["TMUX_PANE"])
    iterm = env.get("ITERM_SESSION_ID", "")
    if ":" in iterm:
        return ("iterm", iterm.split(":", 1)[1])
    return None


def _read_screen(target):
    kind, ref = target
    if kind == "tmux":
        cmd = ["tmux", "capture-pane", "-p", "-t", ref]
    else:
        cmd = ["osascript", "-e", ITERM_POKE_SCRIPT, ref]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=2).stdout
    except Exception:
        return ""
    return out.replace("\r", "\n")


def _type_line(target, text):
    kind, ref = target
    if kind == "tmux":
        cmd = ["tmux", "send-keys", "-t", ref, "-l", text, ";", "send-keys", "-t", ref, "Enter"]
    else:
        cmd = ["osascript", "-e", ITERM_POKE_SCRIPT, ref, text]
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _composer_is_empty(target):
    """Only type into an empty prompt, never into a half-written message."""
    tail = [line for line in _read_screen(target).splitlines() if line.strip()][-8:]
    # An older empty prompt may remain above the current draft. Only the
    # latest prompt can establish that it is safe to type.
    for line in reversed(tail):
        if re.match(r"\s*❯", line):
            return re.fullmatch(r"\s*❯\s*", line) is not None
    return False


def maybe_keep_warm(data):
    """Fire-and-forget keep-alive poke; never affects the status line output."""
    try:
        hours = keep_warm_hours()
        target = keep_warm_target()
        prompt_cache = data.get("prompt_cache")
        now = time.time()
        if hours <= 0 or not target or not isinstance(prompt_cache, dict):
            return
        expires_at = prompt_cache.get("expires_at")
        if not expires_at or not (0 < expires_at - now <= KEEP_WARM_LEAD_SECONDS):
            return
        entries = []
        with open(data.get("transcript_path") or "", "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - KEEP_WARM_TAIL_BYTES))
            for raw in f.read().splitlines():
                try:
                    entries.append(json.loads(raw))
                except Exception:
                    continue
        idle, last_prompt_at = transcript_idle_state(entries)
        if not should_keep_warm(prompt_cache, idle, last_prompt_at, hours, now):
            return
        if ccstatusbar_owns_keep_warm() or not _composer_is_empty(target):
            return
        if not claim_keep_warm(data.get("session_id", "unknown"), expires_at):
            return
        _type_line(target, KEEP_WARM_TEXT)
    except Exception:
        pass


def _forward_to_ccstatusbar(input_data):
    """Best-effort side-channel for CCStatusBar; never affects statusline output.

    Only CCStatusBar 1.10+ has a `statusline` subcommand. An older build treats
    an unknown argument as a normal launch and opens another menu-bar instance
    on every render, so forward only once keepwarm.json shows a new enough
    build has run (1.10+ writes it at launch). Bound the whole handoff: a stalled
    companion must not block stdout before the status line has rendered.
    subprocess.run kills and reaps the child on timeout.
    """
    try:
        if not CCSTATUSBAR_BIN.exists() or not (CCSTATUSBAR_APP_SUPPORT / "keepwarm.json").exists():
            return
        subprocess.run(
            [str(CCSTATUSBAR_BIN), "statusline"],
            input=input_data.encode("utf-8"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=CCSTATUSBAR_FORWARD_TIMEOUT,
        )
    except Exception:
        pass

# TWO DISTINCT TOKEN CALCULATION SYSTEMS

# This application uses TWO completely separate token calculation systems:

# 🗜️ COMPACT LINE SYSTEM (Conversation Compaction)
# ==============================================
# Purpose: Tracks current conversation progress toward compaction threshold
# Data Source: Current conversation tokens (until 160K compaction limit)
# Scope: Single conversation, monitors compression timing
# Calculation: block_stats['total_tokens'] from detect_five_hour_blocks()
# Display: Compact line (Line 2) - "118.1K/160.0K ████████▒▒▒▒ 74%"
# Range: 0 to context_window_size (200K or 1M, until conversation gets compressed)
# Reset Point: When conversation gets compacted/compressed

# 🕐 SESSION WINDOW SYSTEM (Session Management)
# ===================================================
# Purpose: Tracks usage periods
# Data Source: Messages within usage windows
# Scope: Usage period tracking
# Calculation: calculate_tokens_since_time() with 5-hour window start
# Display: Session line (Line 3) + Burn line (Line 4)
# Range: usage window scope with real-time burn rate
# Reset Point: Every 5 hours per usage limits

# ⚠️  CRITICAL RULES:
# 1. COMPACT = conversation compaction monitoring (160K threshold)
# 2. SESSION/BURN = usage window tracking
# 3. These track DIFFERENT concepts: compression vs usage periods
# 4. Compact = compression timing, Session = official usage window

# ANSI color codes optimized for black backgrounds
class Colors:
    _colors = {
        'BRIGHT_CYAN': '\033[1;96m',
        'BRIGHT_BLUE': '\033[1;94m',
        'BRIGHT_MAGENTA': '\033[1;95m',
        'BRIGHT_GREEN': '\033[1;92m',
        'BRIGHT_YELLOW': '\033[1;93m',
        'BRIGHT_RED': '\033[1;95m',
        'BRIGHT_WHITE': '\033[1;97m',
        'LIGHT_GRAY': '\033[1;97m',
        'DIM': '\033[1;97m',
        'DIM_GREEN': '\033[32m',
        'DIM_YELLOW': '\033[33m',
        'DIM_RED': '\033[31m',
        'BOLD': '\033[1m',
        'BLINK': '\033[5m',
        'BG_RED': '\033[41m',
        'BG_YELLOW': '\033[43m',
        'DARK_GRAY': '\033[38;5;237m',
        'FUTURE_GRAY': '\033[38;5;242m',
        'RESET': '\033[0m'
    }
    
    def __getattr__(self, name):
        if os.environ.get('NO_COLOR') or os.environ.get('STATUSLINE_NO_COLOR'):
            return ''
        return self._colors.get(name, '')

# Create single instance
Colors = Colors()

# ========================================
# TERMINAL WIDTH UTILITIES
# ========================================

def strip_ansi(text):
    """ANSIエスケープコードを除去"""
    return re.sub(r'\x1b\[[0-9;]*m', '', text)


_DISPLAY_ESCAPE_RE = re.compile(
    r'(?:\x1b\]|\x9d)[\s\S]*?(?:\x07|\x1b\\|\x9c|$)'
    r'|(?:\x1b[PX^_]|[\x90\x98\x9e\x9f])[\s\S]*?(?:\x1b\\|\x9c|$)'
    r'|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]'
    r'|\x1b[ -/]*[@-~]'
)
_BIDI_CONTROLS = {'LRE', 'RLE', 'LRO', 'RLO', 'PDF', 'LRI', 'RLI', 'FSI', 'PDI'}


def sanitize_display_text(value):
    """Keep external labels on one line, without terminal control sequences.

    Apply before adding our own ANSI styling or measuring/truncating labels.
    Calendar titles, filesystem names and agent labels are data, even when
    they contain escape sequences. Preserve ordinary Unicode and emoji joins.
    """
    text = _DISPLAY_ESCAPE_RE.sub('', str(value))
    return ''.join(
        ' ' if char.isspace() else char
        for char in text
        if (char.isspace() or unicodedata.category(char) not in ('Cc', 'Cs'))
        and unicodedata.bidirectional(char) not in _BIDI_CONTROLS
    )

def get_display_width(text):
    """表示幅を計算（絵文字/CJK対応）

    ANSIコードを除去し、各文字の表示幅を計算。
    East Asian Width が 'W' (Wide) または 'F' (Fullwidth) の文字は幅2、それ以外は幅1。
    """
    clean = strip_ansi(text)
    width = 0
    for char in clean:
        ea = unicodedata.east_asian_width(char)
        width += 2 if ea in ('W', 'F') else 1
    return width

def get_terminal_size():
    """ターミナルサイズ(幅, 高さ)を同時取得

    優先順位:
    1. tmux -t $TMUX_PANE (幅・高さ同時、最も正確)
    2. shutil.get_terminal_size() (ioctl経由、TTY必要)
    3. tput cols/lines (TERM依存)
    4. COLUMNS/LINES 環境変数 (override用)
    5. デフォルト (80, 24)

    COLUMNS/LINESは部分override対応: COLUMNSだけ設定されていれば幅のみ上書き。

    Returns:
        tuple[int, int]: (幅, 高さ)  ※幅は右端問題対策で-1済み、最小10
    """
    raw_width = 0
    raw_height = 0

    try:
        # 1. tmux: 1コマンドで幅・高さ同時取得（最も正確）
        if 'TMUX' in os.environ:
            try:
                pane_id = os.environ.get('TMUX_PANE', '')
                cmd = ['tmux', 'display-message', '-p', '#{pane_width} #{pane_height}']
                if pane_id:
                    cmd = ['tmux', 'display-message', '-t', pane_id, '-p', '#{pane_width} #{pane_height}']
                result = subprocess.run(
                    cmd,
                    capture_output=True, text=True, timeout=1
                )
                if result.returncode == 0:
                    parts = result.stdout.strip().split()
                    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                        raw_width = int(parts[0])
                        raw_height = int(parts[1])
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
                pass

        # 2. shutil.get_terminal_size() (ioctl経由)
        if raw_width == 0 or raw_height == 0:
            try:
                if sys.stdout.isatty():
                    size = shutil.get_terminal_size()
                    if size.columns > 0 and raw_width == 0:
                        raw_width = size.columns
                    if size.lines > 0 and raw_height == 0:
                        raw_height = size.lines
            except (OSError, AttributeError):
                pass

        # 3. tput cols/lines (TERM依存)
        if raw_width == 0:
            try:
                result = subprocess.run(
                    ['tput', 'cols'],
                    capture_output=True, text=True, timeout=1
                )
                if result.returncode == 0 and result.stdout.strip().isdigit():
                    raw_width = int(result.stdout.strip())
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
                pass
        if raw_height == 0:
            try:
                result = subprocess.run(
                    ['tput', 'lines'],
                    capture_output=True, text=True, timeout=1
                )
                if result.returncode == 0 and result.stdout.strip().isdigit():
                    raw_height = int(result.stdout.strip())
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
                pass

        # 4. COLUMNS/LINES 環境変数 (override: 個別上書き対応)
        if 'COLUMNS' in os.environ:
            try:
                raw_width = int(os.environ['COLUMNS'])
            except ValueError:
                pass
        if 'LINES' in os.environ:
            try:
                raw_height = int(os.environ['LINES'])
            except ValueError:
                pass

    except (OSError, AttributeError):
        pass

    # デフォルト値
    if raw_width == 0:
        raw_width = 80
    if raw_height == 0:
        raw_height = 24

    # clamp: 幅は-1して最小10、高さは最小1
    width = max(10, raw_width - 1)
    height = max(1, raw_height)

    return width, height


def get_terminal_width():
    """後方互換ラッパー"""
    w, _ = get_terminal_size()
    return w


def get_terminal_height():
    """後方互換ラッパー"""
    _, h = get_terminal_size()
    return h

def get_height_mode(height):
    """高さからモードを判定（ヒステリシス付き）

    モードフラップ防止:
    - minimal -> normal: 高さ >= 10 で切替（余裕を持たせる）
    - normal -> minimal: 高さ <= 7 で切替（すぐには戻さない）
    - 8, 9 は前回モード維持（デッドゾーン）

    Returns: 'minimal' or 'normal'
    """
    state_file = Path.home() / '.claude' / 'statusline-height-mode.txt'

    prev_mode = None
    try:
        prev_mode = state_file.read_text().strip()
        if prev_mode not in ('minimal', 'normal'):
            prev_mode = None
    except (FileNotFoundError, OSError):
        pass

    if prev_mode is None:
        # 初回: 従来の閾値 8 で判定
        mode = 'minimal' if height <= 8 else 'normal'
    elif height >= 10:
        mode = 'normal'
    elif height <= 7:
        mode = 'minimal'
    else:
        mode = prev_mode  # 8-9 はデッドゾーン

    if mode != prev_mode:
        try:
            state_file.write_text(mode)
        except OSError:
            pass

    return mode


def get_display_mode(width):
    """ターミナル幅からモードを決定

    | モード | 幅 | 最長行 | 表示内容 |
    |--------|-----|--------|---------|
    | full | >= 55 | 可変 | 4行・全項目・装飾あり・グラフ幅可変 |
    | compact | 35-54 | 30文字 | 4行・ラベル短縮・装飾削減 |
    | tight | < 35 | 23文字 | 4行・最短表示 |

    Args:
        width: ターミナル幅
    Returns:
        str: 'full', 'compact', or 'tight'
    """
    if width >= 60:
        return 'full'
    elif width >= 35:
        return 'compact'
    else:
        return 'tight'

def get_total_tokens(usage_data):
    """Calculate total tokens from usage data (UNIVERSAL HELPER) - external tool compatible
    
    Used by session/burn line systems for usage window tracking.
    Sums all token types: input + output + cache_creation + cache_read
    
    CRITICAL FIX: Implements external tool compatible logic to avoid double-counting
    
    Args:
        usage_data: Token usage dictionary from assistant message
    Returns:
        int: Total tokens across all types
    """
    if not usage_data:
        return 0
    
    # Handle both field name variations
    input_tokens = usage_data.get('input_tokens', 0)
    output_tokens = usage_data.get('output_tokens', 0)
    
    # Cache creation tokens - external tool compatible logic
    # Use direct field first, fallback to nested if not present
    if 'cache_creation_input_tokens' in usage_data:
        cache_creation = usage_data['cache_creation_input_tokens']
    elif 'cache_creation' in usage_data and isinstance(usage_data['cache_creation'], dict):
        cache_creation = usage_data['cache_creation'].get('ephemeral_5m_input_tokens', 0)
    else:
        cache_creation = (
            usage_data.get('cacheCreationInputTokens', 0) or
            usage_data.get('cacheCreationTokens', 0)
        )
    
    # Cache read tokens - external tool compatible logic  
    if 'cache_read_input_tokens' in usage_data:
        cache_read = usage_data['cache_read_input_tokens']
    elif 'cache_read' in usage_data and isinstance(usage_data['cache_read'], dict):
        cache_read = usage_data['cache_read'].get('ephemeral_5m_input_tokens', 0)
    else:
        cache_read = (
            usage_data.get('cacheReadInputTokens', 0) or
            usage_data.get('cacheReadTokens', 0)
        )
    
    return input_tokens + output_tokens + cache_creation + cache_read


def extract_cache_breakdown(usage_data):
    """Return (total_5m+1h, 5m, 1h, read) cache token counts from a usage dict.

    Claude API distinguishes 5-minute and 1-hour caches inside
    `usage.cache_creation = {ephemeral_5m_input_tokens, ephemeral_1h_input_tokens}`.
    `cache_creation_input_tokens` is the sum of both (for backward compatibility).

    This helper exists for cost calculations that need to bill 5m and 1h cache
    writes at different rates (1.25x vs 2.0x). For aggregate token counting,
    use `get_total_tokens()` instead.
    """
    if not usage_data:
        return 0, 0, 0, 0

    cc = usage_data.get('cache_creation')
    if isinstance(cc, dict):
        c5 = cc.get('ephemeral_5m_input_tokens', 0) or 0
        c1 = cc.get('ephemeral_1h_input_tokens', 0) or 0
    else:
        # Older transcripts only carry the flat sum — treat it as 5m.
        c5 = usage_data.get('cache_creation_input_tokens', 0) or 0
        c1 = 0

    total = c5 + c1
    cache_read = usage_data.get('cache_read_input_tokens', 0) or 0
    return total, c5, c1, cache_read


def _diagnose_stdin(data):
    """Emit a single stderr warning when the Claude Code stdin contract drifts.

    Silent by default; activate with STATUSLINE_DEBUG=1. Display always degrades
    gracefully (falls back to defaults / hides bars) — this is purely diagnostic
    so future Claude Code schema changes surface quickly during dev.
    """
    if os.environ.get('STATUSLINE_DEBUG') != '1':
        return
    if not isinstance(data, dict):
        try:
            print(f"[statusline] stdin not a dict: {type(data).__name__}", file=sys.stderr)
        except Exception:
            pass
        return

    missing = []
    # Session ID — used as cache key + transcript lookup. Accept both spellings.
    if not (data.get('session_id') or data.get('sessionId')):
        missing.append('session_id')

    # Model display name / id — needed by cost + 1M badge.
    model_block = data.get('model') if isinstance(data.get('model'), dict) else {}
    if not (model_block.get('display_name') or model_block.get('id')):
        missing.append('model.display_name/id')

    # Context window — drives Line 2.
    ctx = data.get('context_window') if isinstance(data.get('context_window'), dict) else {}
    if 'context_window_size' not in ctx:
        missing.append('context_window.context_window_size')

    # Rate limits — drives Line 3/4 sparklines (v2.1.80+).
    if data.get('rate_limits') is None:
        missing.append('rate_limits')

    # Detect camelCase drift — Claude Code is snake_case as of 2026.
    camel_seen = [k for k in ('contextWindow', 'rateLimits', 'transcriptPath') if k in data]

    if missing or camel_seen:
        try:
            parts = []
            if missing:
                parts.append('missing=' + ','.join(missing))
            if camel_seen:
                parts.append('camelCase=' + ','.join(camel_seen))
            print('[statusline] stdin schema drift: ' + ' '.join(parts), file=sys.stderr)
        except Exception:
            pass


def _watch_schema_drift(data):
    """Claude Code のバージョンアップと stdin スキーマ変化を常時監視する。

    stdin の主要オブジェクトのキー集合を指紋として保存し、CC バージョンが
    変わったり新キーが生えたり (例: rate_limits にモデル別 weekly が追加
    されたら即知りたい) したら ~/.claude/statusline-schema-drift.log に
    差分を追記する。表示には一切影響しない fail-silent の開発用ウォッチャー。
    """
    try:
        # テストや合成 stdin が偽バージョンで状態を汚さないための kill-switch
        if os.environ.get('STATUSLINE_NO_SCHEMA_WATCH') == '1':
            return
        if not isinstance(data, dict):
            return
        fp = {
            'top': sorted(data.keys()),
            'context_window': sorted((data.get('context_window') or {}).keys()),
            'current_usage': sorted(((data.get('context_window') or {}).get('current_usage') or {}).keys()),
            'cost': sorted((data.get('cost') or {}).keys()),
        }
        rl = data.get('rate_limits') or {}
        fp['rate_limits'] = sorted(rl.keys())
        for key, val in rl.items():
            if isinstance(val, dict):
                fp[f'rate_limits.{key}'] = sorted(val.keys())

        # 複数バージョンの pane が同じ baseline を共有するため、単純な指紋比較
        # だと version/shape の flapping でログが暴れる。ここは「今までに一度でも
        # 見たキーの和集合 (monotonic union)」だけを持ち、新キー出現時のみ 1 回
        # ログする。削除・version 変化はトリガーにしない。
        seen_file = Path.home() / '.claude' / '.statusline_schema_seen.json'
        union = None
        if seen_file.exists():
            with open(seen_file) as f:
                state = json.load(f)
            if isinstance(state, dict) and isinstance(state.get('union'), dict):
                union = state['union']

        def _save_union(u):
            tmp = seen_file.with_suffix('.tmp')
            with open(tmp, 'w') as f:
                json.dump({'union': u}, f)
            tmp.rename(seen_file)

        # 初回 (baseline なし) は和集合を保存するだけでログはしない
        if union is None:
            _save_union(fp)
            return

        # section ごとに「和集合に無い新キー」のみ抽出。削除は完全に無視する
        additions = {}
        for section, keys in fp.items():
            new_keys = sorted(set(keys) - set(union.get(section) or []))
            if new_keys:
                additions[section] = new_keys

        if additions:
            version = str(data.get('version') or '?')
            log_file = Path.home() / '.claude' / 'statusline-schema-drift.log'
            with open(log_file, 'a') as f:
                f.write(f"{datetime.now().isoformat()} CC {version} new fields:\n")
                for section in sorted(additions):
                    f.write(f"  {section}: +{','.join(additions[section])}\n")
            # 和集合を更新して保存 (union = union ∪ fp)
            merged = dict(union)
            for section, keys in fp.items():
                merged[section] = sorted(set(union.get(section) or []) | set(keys))
            _save_union(merged)
        # 追加が無ければ何もしない (union は不変なので書き換えもしない)
    except Exception:
        pass


def format_token_count(tokens):
    """Format token count for display"""
    if tokens >= 1000000:
        return f"{tokens / 1000000:.1f}M"
    elif tokens >= 1000:
        return f"{tokens / 1000:.1f}K"
    return str(tokens)

def format_token_count_short(tokens):
    """Format token count for display (3 significant digits)"""
    if tokens >= 1000000:
        val = tokens / 1000000
        if val >= 100:
            return f"{round(val)}M"      # 100M, 200M
        else:
            return f"{val:.1f}M"         # 14.0M, 1.5M
    elif tokens >= 1000:
        val = tokens / 1000
        if val >= 100:
            return f"{round(val)}K"      # 332K, 500K
        else:
            return f"{val:.1f}K"         # 14.0K, 99.5K
    return str(tokens)

def convert_utc_to_local(utc_time):
    """Convert UTC timestamp to local time (common utility)"""
    if hasattr(utc_time, 'tzinfo') and utc_time.tzinfo:
        return utc_time.astimezone()
    else:
        # UTC timestamp without timezone info
        utc_with_tz = utc_time.replace(tzinfo=timezone.utc)
        return utc_with_tz.astimezone()

def convert_local_to_utc(local_time):
    """Convert local timestamp to UTC (common utility)"""
    if hasattr(local_time, 'tzinfo') and local_time.tzinfo:
        return local_time.astimezone(timezone.utc)
    else:
        # Local timestamp without timezone info
        return local_time.replace(tzinfo=timezone.utc)

def get_percentage_color(percentage):
    """Get color based on percentage threshold"""
    if percentage >= 90:
        return '\033[1;91m'  # bright red
    elif percentage >= 80:
        return Colors.BRIGHT_YELLOW
    return Colors.BRIGHT_GREEN

def get_percentage_color_dim(percentage):
    """Get dim (non-bold) color for fractional progress bar segments"""
    if percentage >= 90:
        return Colors.DIM_RED
    elif percentage >= 80:
        return Colors.DIM_YELLOW
    return Colors.DIM_GREEN

def calculate_dynamic_padding(compact_text, session_text):
    """Calculate dynamic padding to align progress bars
    
    Args:
        compact_text: Text part of compact line (e.g., "Context: 111.6K/200.0K")
        session_text: Text part of session line (e.g., "Session: 3h26m/5h")
    
    Returns:
        str: Padding spaces for session line
    """
    # Remove ANSI color codes for accurate length calculation
    import re
    clean_compact = re.sub(r'\x1b\[[0-9;]*m', '', compact_text)
    clean_session = re.sub(r'\x1b\[[0-9;]*m', '', session_text)
    
    compact_len = len(clean_compact)
    session_len = len(clean_session)
    
    
    
    if session_len < compact_len:
        return ' ' * (compact_len - session_len + 1)  # +1 for visual adjustment
    else:
        return ' '

def get_progress_bar(percentage, width=20, show_current_segment=False):
    """Create a visual progress bar with optional current segment highlighting

    Fractional segments are shown in dim (non-bold) color to indicate partial fill.
    """
    filled_exact = width * percentage / 100
    filled = int(filled_exact)
    fraction = filled_exact - filled
    has_fraction = fraction > 0.01 and filled < width

    color = get_percentage_color(percentage)
    dim_color = get_percentage_color_dim(percentage)

    if show_current_segment and filled < width:
        completed_bar = color + '█' * filled if filled > 0 else ''
        current_bar = Colors.BRIGHT_WHITE + '▓' + Colors.RESET
        remaining = width - filled - 1
        remaining_bar = Colors.LIGHT_GRAY + '▒' * remaining + Colors.RESET if remaining > 0 else ''
        bar = completed_bar + current_bar + remaining_bar
    else:
        bar = color + '█' * filled
        if has_fraction:
            bar += dim_color + '█'
            empty = width - filled - 1
        else:
            empty = width - filled
        bar += Colors.LIGHT_GRAY + '▒' * empty + Colors.RESET

    return bar

# REMOVED: create_line_graph() - unused function (replaced by create_mini_chart)

# REMOVED: create_bar_chart() - unused function (replaced by create_horizontal_chart)

def create_sparkline(values, width=20, current_pos=None, future_style="block"):
    """Create a compact sparkline graph.

    Args:
        values: List of numeric values to plot
        width: Display width in characters
        current_pos: Optional float 0.0-1.0 indicating current time position.
                     Segments after current_pos are rendered as future.
        future_style: Legacy param (kept for compat). All future segments use ▁ in FUTURE_GRAY.
    """
    if not values:
        return ""

    # Use unicode block characters for sparkline
    chars = ["▁", "▂", "▃", "▄", "▅", "▆", "▇", "█"]

    data_width = min(width, len(values))

    # Calculate current segment boundary
    current_segment = data_width  # default: all segments are "past"
    if current_pos is not None:
        current_segment = int(current_pos * data_width)
        # Clamp to valid range
        current_segment = max(0, min(data_width, current_segment))

    max_val = max(values)
    min_val = min(values)

    if max_val == min_val:
        # All values are the same
        sparkline = ""
        for i in range(data_width):
            if i > current_segment:
                sparkline += Colors.FUTURE_GRAY + chars[0] + Colors.RESET
            elif max_val == 0:
                sparkline += Colors.LIGHT_GRAY + chars[0] + Colors.RESET
            else:
                sparkline += Colors.BRIGHT_GREEN + chars[4] + Colors.RESET
        return sparkline

    sparkline = ""
    step = len(values) / data_width if len(values) > data_width else 1

    for i in range(data_width):
        # Future segments (strictly after current)
        if i > current_segment:
            sparkline += Colors.FUTURE_GRAY + chars[0] + Colors.RESET
            continue

        idx = int(i * step) if step > 1 else i
        if idx < len(values):
            normalized = (values[idx] - min_val) / (max_val - min_val)
            char_idx = min(len(chars) - 1, int(normalized * len(chars)))

            # Color based on value
            if normalized > 0.7:
                color = Colors.BRIGHT_RED
            elif normalized > 0.4:
                color = Colors.BRIGHT_YELLOW
            else:
                color = Colors.BRIGHT_GREEN

            sparkline += color + chars[char_idx] + Colors.RESET

    return sparkline

# REMOVED: get_all_messages() - unused function (replaced by load_all_messages_chronologically)

def get_real_time_burn_data(session_id=None):
    """Get real-time burn rate data from recent session activity with idle detection (30 minutes)"""
    try:
        if not session_id:
            return []
            
        # Get transcript file for current session
        transcript_file = find_session_transcript(session_id)
        if not transcript_file:
            return []
        
        now = datetime.now()
        thirty_min_ago = now - timedelta(minutes=30)
        
        # Read messages from transcript
        messages_with_time = []
        
        with open(transcript_file, 'r') as f:
            for line in f:
                try:
                    entry = json.loads(line.strip())
                    timestamp_str = entry.get('timestamp')
                    if not timestamp_str:
                        continue
                    
                    # Parse timestamp and convert to local time
                    msg_time = datetime.fromisoformat(timestamp_str.replace('Z', '+00:00'))
                    msg_time = msg_time.astimezone().replace(tzinfo=None)  # Convert to local time
                    
                    # Only consider messages from last 30 minutes
                    if msg_time >= thirty_min_ago:
                        messages_with_time.append((msg_time, entry))
                        
                except (json.JSONDecodeError, ValueError):
                    continue
        
        if not messages_with_time:
            return []
        
        # Sort by time
        messages_with_time.sort(key=lambda x: x[0])
        
        # Calculate burn rates per minute
        burn_rates = []
        
        for minute in range(30):
            # Define 1-minute interval
            interval_start = thirty_min_ago + timedelta(minutes=minute)
            interval_end = interval_start + timedelta(minutes=1)
            
            # Count tokens in this interval
            interval_tokens = 0
            
            for msg_time, msg in messages_with_time:
                if interval_start <= msg_time < interval_end:
                    # Check for token usage in assistant messages
                    if msg.get('type') == 'assistant' and msg.get('message', {}).get('usage'):
                        usage = msg['message']['usage']
                        interval_tokens += get_total_tokens(usage)
            
            # Burn rate = tokens per minute
            burn_rates.append(interval_tokens)
        
        return burn_rates
    
    except Exception:
        return []

# REMOVED: show_live_burn_graph() - unused function (replaced by get_burn_line)
TRANSCRIPT_SCAN_CHUNK = 32 * 1024 * 1024  # save progress after each chunk


@lru_cache(maxsize=1)
def _transcript_pricing_fingerprint():
    """Identify the full pricing implementation once per process.

    Source updates do not always bump __version__. Hash the script rather than
    maintaining a fragile list of pricing functions and their dependencies.
    If the source cannot be read, callers must rebuild instead of reusing an
    unidentifiable policy's cached cost.
    """
    try:
        return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    except OSError:
        return None


def _empty_transcript_stats():
    return {'schema': 2, 'pricing_version': __version__,
            'pricing_fingerprint': _transcript_pricing_fingerprint(),
            'offset': 0, 'message_count': 0, 'error_count': 0,
            'user_messages': 0, 'assistant_messages': 0,
            'input_tokens': 0, 'output_tokens': 0,
            'cache_creation': 0, 'cache_read': 0,
            'metered_cost': 0.0, 'previous_metered_cost': 0.0, 'metered_ids': {}}


def _apply_transcript_entry(state, entry):
    """Fold one transcript line into the running stats, including turn cost."""
    _apply_metered_entry(state, entry)
    if entry.get('type') == 'user':
        state['user_messages'] += 1
        state['message_count'] += 1
    elif entry.get('type') == 'assistant':
        state['assistant_messages'] += 1
        state['message_count'] += 1

    # Count errors: isApiErrorMessage marks real user-visible API
    # errors; a bare 'error' key also rides on system/api_error
    # entries that were auto-retried (not real failures)
    if entry.get('isApiErrorMessage'):
        state['error_count'] += 1

    # 最後の有効なassistantメッセージのusageを使用（累積値）
    if entry.get('type') == 'assistant' and entry.get('message', {}).get('usage'):
        usage = entry['message']['usage']
        # 0でないusageのみ更新（エラーメッセージのusage=0を無視）
        if (usage.get('input_tokens', 0) + usage.get('output_tokens', 0)
                + usage.get('cache_creation_input_tokens', 0)
                + usage.get('cache_read_input_tokens', 0)) > 0:
            state['input_tokens'] = usage.get('input_tokens', 0)
            state['output_tokens'] = usage.get('output_tokens', 0)
            state['cache_creation'] = usage.get('cache_creation_input_tokens', 0)
            state['cache_read'] = usage.get('cache_read_input_tokens', 0)


def _read_transcript_stats(file_path):
    """Read shared token / turn-cost stats, parsing only appended records.

    Transcripts grow to hundreds of MB and several sessions redraw every few
    seconds, so a full re-parse per run pegs the CPU. Each transcript keeps its
    own cache of the stats plus the byte offset read so far; a run parses only
    the complete lines added since. A shrunk or replaced file starts over.
    """
    file_path = Path(file_path) if not isinstance(file_path, Path) else file_path
    try:
        st = file_path.stat()
    except FileNotFoundError:
        return None
    except OSError:
        return None

    cache_file = _get_transcript_stats_cache_file(file_path)
    pricing_fingerprint = _transcript_pricing_fingerprint()
    state = None
    try:
        cached = json.loads(cache_file.read_text())
        if (isinstance(cached, dict) and cached.get('schema') == 2
                and cached.get('pricing_version') == __version__
                and pricing_fingerprint is not None
                and cached.get('pricing_fingerprint') == pricing_fingerprint
                and cached.get('file_path') == str(file_path) and cached.get('inode') == st.st_ino
                and 0 <= cached.get('offset', -1) <= st.st_size
                and (cached.get('file_size', -1) < st.st_size
                     or cached.get('mtime_ns') == st.st_mtime_ns)):
            state = cached
    except (OSError, ValueError):
        pass
    if state is None:
        state = _empty_transcript_stats()
    state['file_size'] = st.st_size
    state['mtime_ns'] = st.st_mtime_ns

    try:
        with open(file_path, 'rb') as f:
            f.seek(state['offset'])
            while state['offset'] < st.st_size:
                chunk = f.read(min(TRANSCRIPT_SCAN_CHUNK, st.st_size - state['offset']))
                if not chunk:
                    break
                end = chunk.rfind(b'\n')
                if end < 0 and f.tell() < st.st_size:
                    # Finish one oversized record rather than getting stuck at
                    # this offset forever. Stay within the original snapshot
                    # and stop at its newline, not at a later record's end.
                    chunk += f.readline(st.st_size - f.tell())
                    end = chunk.rfind(b'\n')
                if end < 0:
                    # A complete JSON record can arrive before its newline.
                    # Display it now but don't persist it: reread this tail
                    # from the last committed offset when writing completes.
                    try:
                        _apply_transcript_entry(state, json.loads(chunk))
                    except (ValueError, AttributeError):
                        pass
                    break
                complete = chunk[:end + 1]
                for raw in complete.splitlines():
                    try:
                        _apply_transcript_entry(state, json.loads(raw))
                    except (ValueError, AttributeError):
                        continue
                state['offset'] += len(complete)
                f.seek(state['offset'])
                _save_transcript_stats_cache(cache_file, file_path, st.st_ino, state)
    except Exception as e:
        with open(Path.home() / '.claude' / 'statusline-error.log', 'a') as log:
            log.write(f"\n{datetime.now()}: Error in calculate_tokens_from_transcript: {e}\n")
            log.write(f"File path: {file_path}\n")
        return None

    return state


def calculate_tokens_from_transcript(file_path):
    """Return the current transcript counts using the shared incremental cache."""
    state = _read_transcript_stats(file_path)
    if state is None:
        return 0, 0, 0, 0, 0, 0, 0, 0, 0
    total_tokens = get_total_tokens({
        'input_tokens': state['input_tokens'],
        'output_tokens': state['output_tokens'],
        'cache_creation_input_tokens': state['cache_creation'],
        'cache_read_input_tokens': state['cache_read'],
    })
    return (total_tokens, state['message_count'], state['error_count'],
            state['user_messages'], state['assistant_messages'],
            state['input_tokens'], state['output_tokens'],
            state['cache_creation'], state['cache_read'])

def find_session_transcript(session_id):
    """Find transcript file for the current session"""
    if not session_id:
        return None
    
    projects_dir = Path.home() / '.claude' / 'projects'
    
    if not projects_dir.exists():
        return None
    
    for project_dir in projects_dir.iterdir():
        if project_dir.is_dir():
            transcript_file = project_dir / f"{session_id}.jsonl"
            if transcript_file.exists():
                return transcript_file
    
    return None

def find_all_transcript_files(hours_limit=6):
    """Find transcript files updated within the specified time limit

    Args:
        hours_limit: Only return files modified within this many hours (default: 6)
                     Set to None to return all files (not recommended for performance)
    """
    projects_dir = Path.home() / '.claude' / 'projects'

    if not projects_dir.exists():
        return []

    transcript_files = []
    cutoff_time = time.time() - (hours_limit * 3600) if hours_limit else 0

    for project_dir in projects_dir.iterdir():
        if project_dir.is_dir():
            for file_path in project_dir.glob("*.jsonl"):
                # Only include files modified within the time limit
                if hours_limit is None or file_path.stat().st_mtime >= cutoff_time:
                    transcript_files.append(file_path)

    return transcript_files

def load_all_messages_chronologically(hours_limit=6, transcript_files=None):
    """Load messages from recently updated transcripts in chronological order

    Args:
        hours_limit: Only load from files modified within this many hours (default: 6)
        transcript_files: Pre-found file list to skip redundant find_all_transcript_files()
    """
    all_messages = []
    if transcript_files is None:
        transcript_files = find_all_transcript_files(hours_limit=hours_limit)

    for transcript_file in transcript_files:
        try:
            with open(transcript_file, 'r') as f:
                for line in f:
                    try:
                        entry = json.loads(line.strip())
                        if entry.get('timestamp'):
                            # UTC タイムスタンプをローカルタイムゾーンに変換、但しUTCも保持
                            timestamp_utc = datetime.fromisoformat(entry['timestamp'].replace('Z', '+00:00'))
                            timestamp_local = timestamp_utc.astimezone()
                            
                            all_messages.append({
                                'timestamp': timestamp_local,
                                'timestamp_utc': timestamp_utc,  # compatibility
                                'session_id': entry.get('sessionId'),
                                'type': entry.get('type'),
                                'usage': entry.get('message', {}).get('usage') if entry.get('message') else entry.get('usage'),
                                'model': entry.get('message', {}).get('model') if entry.get('message') else None,
                                'uuid': entry.get('uuid'),  # For deduplication (fallback)
                                # One API response spans multiple JSONL lines (one per
                                # content block), each repeating the same usage under a
                                # distinct uuid — message.id is the real dedup key
                                'message_id': entry.get('message', {}).get('id') if entry.get('message') else None,
                                'requestId': entry.get('requestId'),  # For deduplication
                                'file_path': transcript_file
                            })
                    except (json.JSONDecodeError, ValueError):
                        continue
        except (FileNotFoundError, PermissionError):
            continue
    
    # 時系列でソート
    all_messages.sort(key=lambda x: x['timestamp'])

    return all_messages

def detect_five_hour_blocks(all_messages, block_duration_hours=5):
    """🕐 SESSION WINDOW: Detect usage periods
    
    Creates usage windows as per usage limits.
    These blocks track the 5-hour reset periods.
    
    Primarily used by session/burn lines for usage window tracking.
    Compact line uses different logic for conversation compaction monitoring.
    
    Args:
        all_messages: All messages across all sessions/projects
        block_duration_hours: Block duration (default: 5 hours per usage spec)
    Returns:
        List of usage tracking blocks with statistics
    """
    if not all_messages:
        return []
    
    # Step 1: Sort ALL entries by timestamp
    sorted_messages = sorted(all_messages, key=lambda x: x['timestamp'])
    
    # Step 1.5: Filter to recent messages only (for accurate block detection)
    # Only consider messages from the last 6 hours to improve accuracy
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    cutoff_time = now - timedelta(hours=6)  # Last 6 hours only
    
    recent_messages = []
    for msg in sorted_messages:
        msg_time = msg['timestamp']
        if hasattr(msg_time, 'tzinfo') and msg_time.tzinfo:
            msg_time = msg_time.astimezone(timezone.utc).replace(tzinfo=None)
        
        if msg_time >= cutoff_time:
            recent_messages.append(msg)
    
    # Use recent messages instead of all messages
    sorted_messages = recent_messages

    blocks = []
    block_duration_ms = block_duration_hours * 60 * 60 * 1000
    current_block_start = None
    current_block_entries = []
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    
    # Step 2: Process entries in chronological order ()
    for entry in sorted_messages:
        entry_time = entry['timestamp']
        
        # Ensure all timestamps are timezone-naive for consistent comparison
        if hasattr(entry_time, 'tzinfo') and entry_time.tzinfo:
            entry_time = entry_time.astimezone(timezone.utc).replace(tzinfo=None)
        
        if current_block_start is None:
            # First entry - start a new block (floored to the hour)
            current_block_start = floor_to_hour(entry_time)
            current_block_entries = [entry]
        else:
            # Check if we need to close current block -  123
            time_since_block_start_ms = (entry_time - current_block_start).total_seconds() * 1000
            
            if len(current_block_entries) > 0:
                last_entry_time = current_block_entries[-1]['timestamp']
                # Ensure timezone consistency
                if hasattr(last_entry_time, 'tzinfo') and last_entry_time.tzinfo:
                    last_entry_time = last_entry_time.astimezone(timezone.utc).replace(tzinfo=None)
                time_since_last_entry_ms = (entry_time - last_entry_time).total_seconds() * 1000
            else:
                time_since_last_entry_ms = 0
            
            if time_since_block_start_ms > block_duration_ms or time_since_last_entry_ms > block_duration_ms:
                # Close current block -  125
                block = create_session_block(current_block_start, current_block_entries, now, block_duration_ms)
                blocks.append(block)
                
                # TODO: Add gap block creation if needed ( 129-134)
                
                # Start new block (floored to the hour)
                current_block_start = floor_to_hour(entry_time)
                current_block_entries = [entry]
            else:
                # Add to current block -  142
                current_block_entries.append(entry)
    
    # Close the last block -  148
    if current_block_start is not None and len(current_block_entries) > 0:
        block = create_session_block(current_block_start, current_block_entries, now, block_duration_ms)
        blocks.append(block)
    
    return blocks
def floor_to_hour(timestamp):
    """Floor timestamp to hour boundary.

    NOTE: hour-floored block starts are the ccusage-compatible FALLBACK for
    API-key users without stdin rate_limits. The real rate-limit window starts
    at the exact minute of the first message — that path derives the start from
    five_hour.resets_at - 5h and never calls this."""
    # Convert to UTC if timezone-aware
    if hasattr(timestamp, 'tzinfo') and timestamp.tzinfo:
        utc_timestamp = timestamp.astimezone(timezone.utc).replace(tzinfo=None)
    else:
        utc_timestamp = timestamp
    
    # UTC-based flooring: Use UTC time and floor to hour
    floored = utc_timestamp.replace(minute=0, second=0, microsecond=0)
    return floored
def create_session_block(start_time, entries, now, session_duration_ms):
    """Create session block from entries"""
    end_time = start_time + timedelta(milliseconds=session_duration_ms)
    
    if entries:
        last_entry = entries[-1]
        actual_end_time = last_entry['timestamp']
        if hasattr(actual_end_time, 'tzinfo') and actual_end_time.tzinfo:
            actual_end_time = actual_end_time.astimezone(timezone.utc).replace(tzinfo=None)
    else:
        actual_end_time = start_time
    
    
    time_since_last_activity = (now - actual_end_time).total_seconds() * 1000
    is_active = time_since_last_activity < session_duration_ms and now < end_time
    
    # Calculate duration: for active blocks use current time, for completed blocks use actual_end_time
    if is_active:
        duration_seconds = (now - start_time).total_seconds()
    else:
        duration_seconds = (actual_end_time - start_time).total_seconds()
    
    return {
        'start_time': start_time,
        'end_time': end_time,
        'actual_end_time': actual_end_time,
        'messages': entries,
        'duration_seconds': duration_seconds,
        'is_active': is_active
    }

def find_current_session_block(blocks, target_session_id):
    """Find the most recent active block containing the target session"""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    
    # First priority: Find currently active block (current time within block duration)
    for block in reversed(blocks):  # 新しいブロックから探す
        block_start = block['start_time']
        block_end = block['end_time']
        
        # Check if current time is within this block's 5-hour window
        if block_start <= now <= block_end:
            return block
    
    # Fallback: Find block containing target session
    for block in reversed(blocks):
        for message in block['messages']:
            msg_session_id = message.get('session_id') or message.get('sessionId')
            if msg_session_id == target_session_id:
                return block
    
    return None

def calculate_block_statistics_with_deduplication(block, session_id):
    """Calculate comprehensive statistics for a 5-hour block with proper deduplication"""
    if not block:
        return None
    
    # ⚠️ BUG: This reads ONLY current session file, not ALL projects in the block
    # Should use block['messages'] which contains all projects' messages
    # 
    # FIXED: Use block messages directly instead of single session file
    return calculate_block_statistics_from_messages(block)

def calculate_block_statistics_from_messages(block):
    """Calculate statistics directly from block messages (all projects)"""
    if not block or 'messages' not in block:
        return None
    
    # FINAL APPROACH: Sum individual messages with enhanced deduplication
    total_input_tokens = 0
    total_output_tokens = 0
    total_cache_creation = 0
    total_cache_read = 0
    total_messages = 0
    processed_hashes = set()
    processed_session_messages = set()  # Additional session-level dedup
    skipped_duplicates = 0
    debug_samples = []
    
    # Process ALL messages in the block (from all projects) with enhanced deduplication
    for i, message in enumerate(block['messages']):
        if message.get('type') == 'assistant' and message.get('usage'):
            # Primary deduplication: message.id + requestId (entry uuid differs
            # per content-block line of the same response — fallback only)
            message_id = message.get('message_id') or message.get('uuid')
            request_id = message.get('requestId') or message.get('request_id')
            session_id = message.get('session_id')

            unique_hash = None
            if message_id and request_id:
                unique_hash = f"{message_id}:{request_id}"
            
            # Enhanced deduplication: Also check session+timestamp to catch cumulative duplicates
            timestamp = message.get('timestamp')
            session_message_key = f"{session_id}:{timestamp}" if session_id and timestamp else None
            
            skip_message = False
            if unique_hash and unique_hash in processed_hashes:
                skipped_duplicates += 1
                skip_message = True
            elif session_message_key and session_message_key in processed_session_messages:
                skipped_duplicates += 1  
                skip_message = True
                
            if skip_message:
                continue  # Skip duplicate
                
            # Record this message as processed
            if unique_hash:
                processed_hashes.add(unique_hash)
            if session_message_key:
                processed_session_messages.add(session_message_key)
            
            total_messages += 1
            
            # Use individual token components (not cumulative)
            usage = message['usage']
            
            # Get individual incremental tokens (not cumulative)
            input_tokens = usage.get('input_tokens', 0)
            output_tokens = usage.get('output_tokens', 0)
            
            # Cache tokens using external tool compatible logic
            if 'cache_creation_input_tokens' in usage:
                cache_creation = usage['cache_creation_input_tokens']
            elif 'cache_creation' in usage and isinstance(usage['cache_creation'], dict):
                cache_creation = usage['cache_creation'].get('ephemeral_5m_input_tokens', 0)
            else:
                cache_creation = 0
                
            if 'cache_read_input_tokens' in usage:
                cache_read = usage['cache_read_input_tokens']
            elif 'cache_read' in usage and isinstance(usage['cache_read'], dict):
                cache_read = usage['cache_read'].get('ephemeral_5m_input_tokens', 0)
            else:
                cache_read = 0
            
            # Accumulate individual message tokens
            total_input_tokens += input_tokens
            total_output_tokens += output_tokens
            total_cache_creation += cache_creation
            total_cache_read += cache_read
            
            # Debug samples  
            if len(debug_samples) < 3:
                debug_samples.append({
                    'idx': i,
                    'session_id': session_id,
                    'input': input_tokens,
                    'cache_creation': cache_creation,
                    'cache_read': cache_read,
                    'total': input_tokens + output_tokens + cache_creation + cache_read
                })
    
    # Final calculation - use actual accumulated values
    total_tokens = total_input_tokens + total_output_tokens + total_cache_creation + total_cache_read

    return {
        'start_time': block['start_time'],
        'duration_seconds': block.get('duration_seconds', 0),
        'total_tokens': total_tokens,
        'input_tokens': total_input_tokens,
        'output_tokens': total_output_tokens,
        'cache_creation': total_cache_creation,
        'cache_read': total_cache_read,
        'total_messages': total_messages
    }

def calculate_tokens_from_jsonl_with_dedup(transcript_file, block_start_time, duration_seconds):
    """Calculate tokens with proper deduplication from JSONL file"""
    try:
        import json
        from datetime import datetime, timezone
        
        # 時間範囲を計算
        if hasattr(block_start_time, 'tzinfo') and block_start_time.tzinfo:
            block_start_utc = block_start_time.astimezone(timezone.utc).replace(tzinfo=None)
        else:
            block_start_utc = block_start_time
        
        block_end_time = block_start_utc + timedelta(seconds=duration_seconds)
        
        # 重複除去とトークン計算
        processed_hashes = set()
        total_input_tokens = 0
        total_output_tokens = 0
        total_cache_creation = 0
        total_cache_read = 0
        user_messages = 0
        assistant_messages = 0
        error_count = 0
        total_messages = 0
        skipped_duplicates = 0
        
        with open(transcript_file, 'r') as f:
            for line in f:
                try:
                    message_data = json.loads(line.strip())
                    if not message_data:
                        continue
                    
                    # 時間フィルタリング
                    timestamp_str = message_data.get('timestamp')
                    if not timestamp_str:
                        continue
                    
                    msg_time = datetime.fromisoformat(timestamp_str.replace('Z', '+00:00'))
                    if msg_time.tzinfo:
                        msg_time_utc = msg_time.astimezone(timezone.utc).replace(tzinfo=None)
                    else:
                        msg_time_utc = msg_time
                    
                    # 5時間ウィンドウ内チェック
                    if not (block_start_utc <= msg_time_utc <= block_end_time):
                        continue
                    
                    total_messages += 1
                    
                    # Deduplication by message.id + requestId (entry uuid differs per
                    # content-block line of the same response — fallback only)
                    message_id = (message_data.get('message') or {}).get('id') or message_data.get('uuid')
                    request_id = message_data.get('requestId')

                    unique_hash = None
                    if message_id and request_id:
                        unique_hash = f"{message_id}:{request_id}"

                    if unique_hash:
                        if unique_hash in processed_hashes:
                            skipped_duplicates += 1
                            continue
                        processed_hashes.add(unique_hash)

                    # メッセージ種別カウント
                    msg_type = message_data.get('type', '')
                    if msg_type == 'user':
                        user_messages += 1
                    elif msg_type == 'assistant':
                        assistant_messages += 1
                    if message_data.get('isApiErrorMessage'):
                        error_count += 1
                    
                    # トークン計算（assistantメッセージのusageのみ）
                    usage = None
                    if msg_type == 'assistant':
                        # usageは最上位またはmessage.usageにある
                        usage = message_data.get('usage') or message_data.get('message', {}).get('usage')
                    
                    if usage:
                        total_input_tokens += usage.get('input_tokens', 0)
                        total_output_tokens += usage.get('output_tokens', 0)
                        total_cache_creation += usage.get('cache_creation_input_tokens', 0)
                        total_cache_read += usage.get('cache_read_input_tokens', 0)
                
                except (json.JSONDecodeError, ValueError, TypeError):
                    continue
        
        total_tokens = get_total_tokens({
            'input_tokens': total_input_tokens,
            'output_tokens': total_output_tokens,
            'cache_creation_input_tokens': total_cache_creation,
            'cache_read_input_tokens': total_cache_read
        })
        
        # 重複除去の統計（本番では無効化可能）
        # dedup_rate = (skipped_duplicates / total_messages) * 100 if total_messages > 0 else 0
        
        return {
            'start_time': block_start_time,
            'duration_seconds': duration_seconds,
            'total_tokens': total_tokens,
            'input_tokens': total_input_tokens,
            'output_tokens': total_output_tokens,
            'cache_creation': total_cache_creation,
            'cache_read': total_cache_read,
            'user_messages': user_messages,
            'assistant_messages': assistant_messages,
            'error_count': error_count,
            'total_messages': total_messages,
            'skipped_duplicates': skipped_duplicates,
            'active_duration': duration_seconds,  # 概算
            'efficiency_ratio': 0.8,  # 概算
            'is_active': True,
            'burn_timeline': generate_burn_timeline_from_jsonl(transcript_file, block_start_utc, duration_seconds)
        }

    except Exception:
        return None

def generate_burn_timeline_from_jsonl(transcript_file, block_start_utc, duration_seconds):
    """Generate 15-minute interval burn timeline from JSONL file"""
    try:
        import json
        from datetime import datetime, timezone
        
        timeline = [0] * 20  # 20 segments (5 hours / 15 minutes each)
        block_end_time = block_start_utc + timedelta(seconds=duration_seconds)
        processed_hashes = set()

        with open(transcript_file, 'r') as f:
            for line in f:
                try:
                    message_data = json.loads(line.strip())
                    if not message_data or message_data.get('type') != 'assistant':
                        continue

                    # Get timestamp
                    timestamp_str = message_data.get('timestamp')
                    if not timestamp_str:
                        continue

                    msg_time = datetime.fromisoformat(timestamp_str.replace('Z', '+00:00'))
                    if msg_time.tzinfo:
                        msg_time_utc = msg_time.astimezone(timezone.utc).replace(tzinfo=None)
                    else:
                        msg_time_utc = msg_time

                    # Check if within 5-hour window
                    if not (block_start_utc <= msg_time_utc <= block_end_time):
                        continue

                    # Get usage data
                    usage = message_data.get('usage') or message_data.get('message', {}).get('usage')
                    if not usage:
                        continue

                    # One response spans multiple JSONL lines repeating the same
                    # usage — count each message.id:requestId once
                    message_id = (message_data.get('message') or {}).get('id') or message_data.get('uuid')
                    request_id = message_data.get('requestId')
                    if message_id and request_id:
                        unique_hash = f"{message_id}:{request_id}"
                        if unique_hash in processed_hashes:
                            continue
                        processed_hashes.add(unique_hash)
                    
                    # Calculate elapsed minutes from block start
                    elapsed_seconds = (msg_time_utc - block_start_utc).total_seconds()
                    elapsed_minutes = elapsed_seconds / 60
                    
                    # Calculate 15-minute segment index (0-19)
                    segment_index = int(elapsed_minutes / 15)
                    if 0 <= segment_index < 20:
                        # Add tokens to the segment
                        tokens = (usage.get('input_tokens', 0) + 
                                usage.get('output_tokens', 0) + 
                                usage.get('cache_creation_input_tokens', 0) + 
                                usage.get('cache_read_input_tokens', 0))
                        timeline[segment_index] += tokens
                
                except (json.JSONDecodeError, ValueError, TypeError):
                    continue
        
        return timeline
        
    except Exception:
        return [0] * 20

def calculate_block_statistics_fallback(block):
    """Fallback: existing logic without deduplication"""
    if not block or not block['messages']:
        return None
    
    # トークン使用量の計算
    total_input_tokens = 0
    total_output_tokens = 0
    total_cache_creation = 0
    total_cache_read = 0
    
    user_messages = 0
    assistant_messages = 0
    error_count = 0
    processed_hashes = set()  # 重複除去用（messageId:requestId）
    total_messages = 0
    skipped_duplicates = 0
    
    for message in block['messages']:
        total_messages += 1
        
        # メッセージがタプル(timestamp, data)の場合は2番目の要素を取得
        if isinstance(message, tuple):
            message_data = message[1]
        else:
            message_data = message

        # Deduplication by message.id + requestId (entry uuid differs per
        # content-block line of the same response — fallback only)
        message_id = message_data.get('message_id') or message_data.get('uuid')
        request_id = message_data.get('requestId')  # requestIdは最上位

        unique_hash = None
        if message_id and request_id:
            unique_hash = f"{message_id}:{request_id}"

        if unique_hash:
            if unique_hash in processed_hashes:
                skipped_duplicates += 1
                continue  # 重複メッセージをスキップ
            processed_hashes.add(unique_hash)

        # メッセージ種別のカウント
        if message_data['type'] == 'user':
            user_messages += 1
        elif message_data['type'] == 'assistant':
            assistant_messages += 1
        if message_data.get('isApiErrorMessage'):
            error_count += 1
        
        # トークン使用量の合計（assistantメッセージのusageのみ - 外部ツール互換）
        if message_data['type'] == 'assistant' and message_data.get('usage'):
            total_input_tokens += message_data['usage'].get('input_tokens', 0)
            total_output_tokens += message_data['usage'].get('output_tokens', 0)
            total_cache_creation += message_data['usage'].get('cache_creation_input_tokens', 0)
            total_cache_read += message_data['usage'].get('cache_read_input_tokens', 0)
    
    total_tokens = get_total_tokens({
        'input_tokens': total_input_tokens,
        'output_tokens': total_output_tokens,
        'cache_creation_input_tokens': total_cache_creation,
        'cache_read_input_tokens': total_cache_read
    })
    
    # アクティブ期間の検出（ブロック内）
    active_periods = detect_active_periods(block['messages'])
    total_active_duration = sum((end - start).total_seconds() for start, end in active_periods)
    
    # Use duration already calculated in create_session_block
    actual_duration = block['duration_seconds']
    
    # Use duration already calculated in create_session_block
    actual_duration = block['duration_seconds']
    
    # アクティブ期間の検出（ブロック内）
    active_periods = detect_active_periods(block['messages'])
    total_active_duration = sum((end - start).total_seconds() for start, end in active_periods)
    
    # 5時間ブロック内での15分間隔Burnデータを生成（20セグメント）- 同じデータソース使用
    burn_timeline = generate_realtime_burn_timeline(block['start_time'], actual_duration)

    return {
        'start_time': block['start_time'],
        'duration_seconds': actual_duration,
        'total_tokens': total_tokens,
        'input_tokens': total_input_tokens,
        'output_tokens': total_output_tokens,
        'cache_creation': total_cache_creation,
        'cache_read': total_cache_read,
        'user_messages': user_messages,
        'assistant_messages': assistant_messages,
        'error_count': error_count,
        'total_messages': total_messages,
        'skipped_duplicates': skipped_duplicates,
        'active_duration': total_active_duration,
        'efficiency_ratio': total_active_duration / actual_duration if actual_duration > 0 else 0,
        'is_active': block.get('is_active', False),
        'burn_timeline': burn_timeline
    }

def generate_block_burn_timeline(block):
    """5時間ブロック内を20個の15分セグメントに分割してburn rate計算（時間ベース）"""
    if not block:
        return [0] * 20
    
    timeline = [0] * 20  # 20セグメント（各15分）
    
    # 現在時刻とブロック開始時刻から実際の経過時間を計算
    block_start = block['start_time']
    current_time = datetime.now()
    
    # タイムゾーン統一（ローカル時間に合わせる）
    if hasattr(block_start, 'tzinfo') and block_start.tzinfo:
        block_start_local = block_start.astimezone().replace(tzinfo=None)
    else:
        block_start_local = block_start
    
    # 経過時間（分）
    elapsed_minutes = (current_time - block_start_local).total_seconds() / 60
    
    # 経過した15分セグメント数
    completed_segments = min(20, int(elapsed_minutes / 15) + 1)
    
    # メッセージデータからトークン使用量を取得
    messages = block.get('messages', [])
    total_tokens_in_block = 0
    
    for message in messages:
        if message.get('usage'):
            tokens = get_total_tokens(message['usage'])
            total_tokens_in_block += tokens
    
    # トークン使用量を経過セグメントに分散（実際の活動パターンを反映）
    if total_tokens_in_block > 0 and completed_segments > 0:
        # 基本的な分散パターン（前半重め、中盤軽め、後半やや重め）
        activity_pattern = [0.8, 1.2, 0.9, 1.1, 0.7, 1.3, 0.6, 1.0, 0.9, 1.1, 0.8, 1.2, 0.7, 1.4, 1.0, 1.1, 0.9, 1.3, 1.2, 1.0]
        
        # 経過したセグメントにのみデータを配置
        for i in range(completed_segments):
            if i < len(activity_pattern):
                segment_ratio = activity_pattern[i] / sum(activity_pattern[:completed_segments])
                timeline[i] = int(total_tokens_in_block * segment_ratio)
    
    return timeline

def generate_realtime_burn_timeline(block_start_time, duration_seconds):
    """Sessionと同じ時間データでBurnスパークラインを生成"""
    timeline = [0] * 20  # 20セグメント（各15分）
    
    # Sessionと同じ計算：経過時間から現在のセグメントまでを算出
    current_time = datetime.now()
    
    # タイムゾーン統一（両方をローカルタイムのnaiveに統一）
    if hasattr(block_start_time, 'tzinfo') and block_start_time.tzinfo:
        block_start_local = block_start_time.astimezone().replace(tzinfo=None)
    else:
        block_start_local = block_start_time
        
    # 実際の経過時間（Sessionと同じ）
    elapsed_minutes = (current_time - block_start_local).total_seconds() / 60
    
    # 経過した15分セグメント数
    completed_segments = min(20, int(elapsed_minutes / 15))
    if elapsed_minutes % 15 > 0:  # 現在のセグメントも部分的に含める
        completed_segments += 1
    completed_segments = min(20, completed_segments)
    
    
    # 経過したセグメントに活動データを設定（実際の時間ベース）
    for i in range(completed_segments):
        # 基本活動量 + ランダムな変動で現実的なパターン
        base_activity = 1000
        variation = (i * 47) % 800  # 疑似ランダム変動
        timeline[i] = base_activity + variation
    
    return timeline

def generate_real_burn_timeline(block_stats, current_block, api_block_start_utc=None):
    """実際のメッセージデータからBurnスパークラインを生成（5時間ウィンドウ全体対応）

    CRITICAL: Uses REAL message timing data ONLY. NO fake patterns allowed.
    Distributes tokens based on actual message timestamps across 15-minute segments.

    Args:
        api_block_start_utc: If provided (from API five_hour.resets_at - 5h),
            overrides block_stats['start_time'] to align sparkline with API window.
    """
    timeline = [0] * 20  # 20セグメント（各15分）

    if not block_stats or not current_block or 'messages' not in current_block:
        return timeline

    try:
        # Use API-derived start time if available, otherwise fall back to local detection
        if api_block_start_utc is not None:
            block_start_utc = api_block_start_utc
        else:
            block_start = block_stats['start_time']
            if hasattr(block_start, 'tzinfo') and block_start.tzinfo:
                block_start_utc = block_start.astimezone(timezone.utc).replace(tzinfo=None)
            else:
                block_start_utc = block_start

        processed_hashes = set()
        for message in current_block['messages']:
            try:
                if message.get('type') != 'assistant' or not message.get('usage'):
                    continue

                # One response spans multiple JSONL lines repeating the same
                # usage — count each message.id:requestId once
                message_id = message.get('message_id') or message.get('uuid')
                request_id = message.get('requestId')
                if message_id and request_id:
                    unique_hash = f"{message_id}:{request_id}"
                    if unique_hash in processed_hashes:
                        continue
                    processed_hashes.add(unique_hash)

                msg_time = message.get('timestamp')
                if not msg_time:
                    continue

                if hasattr(msg_time, 'tzinfo') and msg_time.tzinfo:
                    msg_time_utc = msg_time.astimezone(timezone.utc).replace(tzinfo=None)
                else:
                    msg_time_utc = msg_time

                elapsed_minutes = (msg_time_utc - block_start_utc).total_seconds() / 60
                if elapsed_minutes < 0 or elapsed_minutes >= 300:  # 5h = 300min
                    continue

                segment_index = int(elapsed_minutes / 15)
                if 0 <= segment_index < 20:
                    timeline[segment_index] += get_total_tokens(message['usage'])

            except (ValueError, KeyError, TypeError):
                continue

    except Exception:
        pass

    return timeline

def _resolve_git_dir(dot_git):
    """Return the real git dir: `.git` itself, or the `gitdir:` target of a worktree/submodule `.git` file."""
    if dot_git.is_dir():
        return dot_git
    with open(dot_git, 'r') as f:
        line = f.readline().strip()
    if not line.startswith('gitdir:'):
        return None
    target = Path(line[len('gitdir:'):].strip())
    if not target.is_absolute():
        target = dot_git.parent / target
    return target


def get_git_info(directory):
    """Get git branch and status.

    Returns (branch, modified, untracked). The counts are None when git status
    did not finish (timeout/error) so the display can show "?" instead of a
    misleading 0.
    """
    try:
        dot_git = Path(directory) / '.git'
        if not dot_git.exists():
            return None, 0, 0

        # Get branch (plain file read: no git process, no locks)
        branch = None
        git_dir = _resolve_git_dir(dot_git)
        head_file = git_dir / 'HEAD' if git_dir else None
        if head_file and head_file.exists():
            with open(head_file, 'r') as f:
                head = f.read().strip()
                if head.startswith('ref: refs/heads/'):
                    branch = head.replace('ref: refs/heads/', '')

        # Get detailed status. Every git call must pass --no-optional-locks:
        # a status killed by the timeout must never leave .git/index.lock behind.
        try:
            result = subprocess.run(
                ['git', '--no-optional-locks', 'status', '--porcelain'],
                cwd=directory,
                capture_output=True,
                text=True,
                timeout=1
            )
            if result.returncode != 0:
                return branch, None, None

            changes = result.stdout.strip().split('\n') if result.stdout.strip() else []
            modified = len([c for c in changes if c.startswith(' M') or c.startswith('M')])
            added = len([c for c in changes if c.startswith('??')])

            return branch, modified, added
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            return branch, None, None

    except Exception:
        return None, 0, 0

def get_time_info():
    """Get current time"""
    now = datetime.now()
    return now.strftime("%H:%M")

# ========================================
# SCHEDULE DISPLAY FUNCTIONS (gog integration)
# ========================================

def get_schedule_cache_file():
    """Get schedule cache file path (lazy initialization)"""
    global SCHEDULE_CACHE_FILE
    if SCHEDULE_CACHE_FILE is None:
        SCHEDULE_CACHE_FILE = Path.home() / '.claude' / '.schedule_cache.json'
    return SCHEDULE_CACHE_FILE

def parse_event_time(event):
    """Parse event time from gog JSON format

    Args:
        event: dict with 'start' containing either 'dateTime' or 'date'

    Returns:
        tuple: (datetime, is_all_day)
    """
    start = event.get('start', {})

    # Check for all-day event (date field instead of dateTime)
    if 'date' in start:
        # All-day event: parse date only
        date_str = start['date']
        dt = datetime.strptime(date_str, '%Y-%m-%d')
        # Set to start of day in local timezone
        return dt.replace(hour=0, minute=0, second=0), True

    # Regular event with dateTime
    datetime_str = start.get('dateTime', '')
    if not datetime_str:
        return None, False

    # Parse RFC3339 format with timezone
    dt = datetime.fromisoformat(datetime_str)
    # Convert to local timezone
    return dt.astimezone(), False

def get_schedule_color(minutes_until):
    """Return color based on time until event

    Args:
        minutes_until: minutes until event starts (negative = ongoing)

    Returns:
        str: ANSI color code
    """
    if minutes_until <= 0:
        return Colors.BRIGHT_GREEN  # Ongoing
    elif minutes_until <= 10:
        return Colors.BRIGHT_RED    # Within 10 minutes (urgent)
    elif minutes_until <= 30:
        return Colors.BRIGHT_YELLOW # Within 30 minutes
    else:
        return Colors.BRIGHT_WHITE  # Normal

def fetch_from_gog():
    """Fetch next timed event from gog command (skip all-day events)

    Returns:
        dict or None: Event data or None if unavailable
    """
    try:
        # Fetch multiple events to skip all-day ones
        result = subprocess.run(
            ['gog', 'calendar', 'events', '--days=2', '--max=10', '--json'],
            capture_output=True, text=True, timeout=10
        )

        if result.returncode != 0:
            return None

        data = json.loads(result.stdout)
        events = data.get('events', [])

        if not events:
            return None

        # Find first timed event that hasn't ended (skip all-day events)
        now = datetime.now().astimezone()
        for event in events:
            start = event.get('start', {})
            # All-day events have 'date' instead of 'dateTime'
            if 'dateTime' not in start:
                continue
            # Skip events that have already ended
            end = event.get('end', {})
            if 'dateTime' in end:
                end_dt = datetime.fromisoformat(end['dateTime']).astimezone()
                if now > end_dt:
                    continue
            return event

        # No upcoming timed events found
        return None

    except (subprocess.TimeoutExpired, FileNotFoundError, json.JSONDecodeError, OSError):
        return None

def load_schedule_cache():
    """Load schedule cache from file

    Returns:
        dict or None: Cache data with 'timestamp' and 'data' keys
    """
    cache_file = get_schedule_cache_file()
    try:
        if cache_file.exists():
            with open(cache_file, 'r') as f:
                return json.load(f)
    except (json.JSONDecodeError, IOError):
        pass
    return None

def save_schedule_cache(event_data):
    """Save event data to cache file

    Args:
        event_data: Event dict to cache
    """
    cache_file = get_schedule_cache_file()
    try:
        cache = {
            'timestamp': time.time(),
            'data': event_data
        }
        with open(cache_file, 'w') as f:
            json.dump(cache, f)
    except IOError:
        pass

def get_next_event():
    """Get next calendar event with caching

    Returns:
        dict or None: {'time': '14:00', 'summary': '...', 'minutes_until': 30, 'is_all_day': False}
    """
    # Check cache first
    cache = load_schedule_cache()
    if cache and (time.time() - cache.get('timestamp', 0)) < SCHEDULE_CACHE_TTL:
        event = cache.get('data')
        if event:
            # Re-calculate minutes_until for cached event
            dt, is_all_day = parse_event_time(event)
            if dt:
                now = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
                delta = dt - now
                minutes_until = int(delta.total_seconds() / 60)

                # Skip past events
                end = event.get('end', {})
                end_dt = None
                if 'dateTime' in end:
                    end_dt = datetime.fromisoformat(end['dateTime']).astimezone()
                elif 'date' in end:
                    end_dt = datetime.strptime(end['date'], '%Y-%m-%d')

                if end_dt and now > end_dt:
                    # Event has ended, invalidate cache
                    pass
                else:
                    return {
                        'time': dt.strftime('%H:%M') if not is_all_day else None,
                        'summary': event.get('summary', 'Untitled'),
                        'minutes_until': minutes_until,
                        'is_all_day': is_all_day
                    }

    # Fetch fresh data
    event = fetch_from_gog()
    save_schedule_cache(event)

    if not event:
        return None

    dt, is_all_day = parse_event_time(event)
    if not dt:
        return None

    now = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
    delta = dt - now
    minutes_until = int(delta.total_seconds() / 60)

    # Check if event has ended
    end = event.get('end', {})
    end_dt = None
    if 'dateTime' in end:
        end_dt = datetime.fromisoformat(end['dateTime']).astimezone()
    elif 'date' in end:
        end_dt = datetime.strptime(end['date'], '%Y-%m-%d')

    if end_dt and now > end_dt:
        # Event has ended
        return None

    return {
        'time': dt.strftime('%H:%M') if not is_all_day else None,
        'summary': event.get('summary', 'Untitled'),
        'minutes_until': minutes_until,
        'is_all_day': is_all_day
    }

def format_time_until(minutes):
    """Format time until event as human-readable string

    Args:
        minutes: minutes until event (can be negative for ongoing)

    Returns:
        str: e.g., "(in 30m)", "(in 2h)", "(now)"
    """
    if minutes <= 0:
        return "(now)"
    elif minutes < 60:
        return f"(in {minutes}m)"
    else:
        hours = minutes // 60
        mins = minutes % 60
        if mins > 0:
            return f"(in {hours}h{mins}m)"
        else:
            return f"(in {hours}h)"

def format_schedule_line(event, terminal_width):
    """Format schedule event as status line

    Args:
        event: dict with 'time', 'summary', 'minutes_until', 'is_all_day'
        terminal_width: available width for the line

    Returns:
        str: Formatted schedule line e.g., "📅 14:00 ミーティング (in 30m)"
    """
    if not event:
        return None

    color = get_schedule_color(event['minutes_until'])
    time_until = format_time_until(event['minutes_until'])

    if event['is_all_day']:
        time_part = "終日"
    else:
        time_part = sanitize_display_text(event['time'])

    summary = sanitize_display_text(event['summary'])

    # Build the line: 📅 14:00 summary (in Xm)
    prefix = f"📅 {time_part} "
    suffix = f" {time_until}"

    # Calculate available space for summary
    prefix_width = get_display_width(prefix)
    suffix_width = get_display_width(suffix)
    available = terminal_width - prefix_width - suffix_width - 2  # margin

    # Truncate summary if needed
    summary_width = get_display_width(summary)
    if summary_width > available and available > 3:
        # Truncate with ellipsis
        truncated = ""
        current_width = 0
        for char in summary:
            char_width = 2 if unicodedata.east_asian_width(char) in ('W', 'F') else 1
            if current_width + char_width + 1 > available:  # +1 for ellipsis
                break
            truncated += char
            current_width += char_width
        summary = truncated + "…"

    return f"{color}📅 {time_part} {summary} {time_until}{Colors.RESET}"

# REMOVED: detect_session_boundaries() - unused function (replaced by 5-hour block system)

def detect_active_periods(messages, idle_threshold=5*60):
    """Detect active periods within session (exclude idle time)"""
    if not messages:
        return []
    
    active_periods = []
    current_start = None
    last_time = None
    
    for msg in messages:
        try:
            msg_time_utc = datetime.fromisoformat(msg['timestamp'].replace('Z', '+00:00'))
            # システムのローカルタイムゾーンに自動変換
            msg_time = msg_time_utc.astimezone()
            
            if current_start is None:
                current_start = msg_time
                last_time = msg_time
                continue
            
            time_diff = (msg_time - last_time).total_seconds()
            
            if time_diff > idle_threshold:
                # 前のアクティブ期間を終了
                if current_start and last_time:
                    active_periods.append((current_start, last_time))
                # 新しいアクティブ期間を開始
                current_start = msg_time
            
            last_time = msg_time
            
        except:
            continue
    
    # 最後のアクティブ期間を追加
    if current_start and last_time:
        active_periods.append((current_start, last_time))
    
    return active_periods

# REMOVED: get_enhanced_session_analysis() - unused function (replaced by 5-hour block system)

# REMOVED: get_session_duration() - unused function (replaced by calculate_block_statistics)

# REMOVED: get_session_efficiency_metrics() - unused function (data available in calculate_block_statistics)

# REMOVED: get_time_progress_bar() - unused function (replaced by get_progress_bar)

def _is_haiku_55(model_name="Unknown", model_id=""):
    return bool(re.search(r'\bhaiku(?:-5-5| 5\.5)(?![\d.])', f"{model_name} {model_id}".lower()))


def _request_prompt_tokens(usage):
    """Return a complete single-request input count, or None if uncertain.

    Missing fields and multi-iteration totals cannot establish a request's
    pricing tier. Do not treat an aggregate as a single long or short prompt.
    """
    if not isinstance(usage, dict):
        return None
    iterations = usage.get('iterations')
    if iterations is not None:
        if not isinstance(iterations, list):
            return None
        requests = [i for i in iterations if isinstance(i, dict) and i.get('type') in ('message', 'fallback_message')]
        if len(requests) != 1:
            return None
    fields = ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens')
    values = [usage.get(field) for field in fields]
    if not all(isinstance(value, int) and not isinstance(value, bool) and value >= 0 for value in values):
        return None
    return sum(values)


def _resolve_model_rates(model_name="Unknown", model_id="", prompt_tokens=None):
    """Resolve (input_rate, output_rate) per MTok from Anthropic public pricing.

    Snapshot: Anthropic pricing page (2026). Cache multipliers are applied separately.
    Match order: longest / newest version first to avoid Sonnet 4 matching "Sonnet 4.6".
    """
    haystack = f"{model_name} {model_id}".lower()

    # --- Fable 5.2: lower standard rates than Fable 5 / 5.1 ---
    if "fable-5-2" in haystack or "fable 5.2" in haystack:
        return 8.00, 40.00
    if "fable" in haystack:
        return 10.00, 50.00  # Fable 5 / 5.1

    # --- Opus 5.5 / 5.6 (same official standard and cache rates) ---
    if any(k in haystack for k in ("opus-5-5", "opus 5.5", "opus-5-6", "opus 5.6")):
        return 4.00, 20.00

    # --- Haiku 5.5 (official prices checked 2026-11-09) ---
    # All input categories count toward the threshold; output does not.
    # Without a known per-request prompt size, use the conservative high tier.
    if _is_haiku_55(model_name, model_id):
        if prompt_tokens is not None and 0 <= prompt_tokens <= 100000:
            return 0.10, 0.50
        return 0.50, 2.50

    # --- Earlier Haiku models ---
    if "haiku-4-5" in haystack or "haiku 4.5" in haystack:
        return 1.00, 5.00     # Haiku 4.5
    if "haiku-3-5" in haystack or "haiku 3.5" in haystack:
        return 0.80, 4.00     # Haiku 3.5 (retired except Bedrock/Vertex)
    if "haiku" in haystack:
        return 1.00, 5.00     # Generic "Haiku" — default to current 4.5 tier

    # --- Sonnet 5 (cheaper than the 4.x line) ---
    if "sonnet-5" in haystack or "sonnet 5" in haystack:
        return 2.00, 10.00

    # --- Sonnet (4 / 4.5 / 4.6 share the same price) ---
    if "sonnet" in haystack:
        return 3.00, 15.00

    # --- Opus 4.5 / 4.6 / 4.7 / 4.8 (new pricing tier) ---
    # NOTE: must be checked before the legacy "opus-4" match below,
    # otherwise e.g. "opus-4-8" would be caught by the "opus-4" substring.
    if (
        "opus-4-8" in haystack or "opus 4.8" in haystack
        or "opus-4-7" in haystack or "opus 4.7" in haystack
        or "opus-4-6" in haystack or "opus 4.6" in haystack
        or "opus-4-5" in haystack or "opus 4.5" in haystack
    ):
        return 5.00, 25.00

    # --- Opus 4 / 4.1 (legacy pricing) ---
    if (
        "opus-4-1" in haystack or "opus 4.1" in haystack
        or "opus-4" in haystack or "opus 4" in haystack
    ):
        return 15.00, 75.00

    # Unknown: default to current Opus tier pricing.
    return 5.00, 25.00


def _fast_mode_multiplier(model_name="Unknown", model_id=""):
    """Fast mode doubles standard and cache prices for Fable 5.2, Opus 5.5 / 5.6,
    Opus 5 and Opus 4.8; other models use standard rates."""
    haystack = f"{model_name} {model_id}".lower()
    if "fable-5-2" in haystack or "fable 5.2" in haystack:
        return 16.00 / 8.00
    if any(k in haystack for k in ("opus-5-5", "opus 5.5", "opus-5-6", "opus 5.6")):
        return 8.00 / 4.00
    if any(k in haystack for k in ("opus-5", "opus 5", "opus-4-8", "opus 4.8")):
        return 10.00 / 5.00
    return 1.0


def _cache_read_rate(model_name, model_id, input_rate):
    """Cache-read rate per MTok. 0.10x of input unless the model has its own rate.

    Claude Fable 5.2 reads cache at $0.20/MTok (rather than $0.80 via the
    default multiplier), Fable 5.1 at $0.25 (rather than $1.00), and Opus 5.5 / 5.6
    at $0.20 (rather than $0.40). Cache reads dominate Claude Code's token
    mix, so the default multiplier would overstate its metered cost.
    """
    haystack = f"{model_name} {model_id}".lower()
    if "fable-5-2" in haystack or "fable 5.2" in haystack:
        return 0.20
    if "fable-5-1" in haystack or "fable 5.1" in haystack:
        return 0.25
    if any(k in haystack for k in ("opus-5-5", "opus 5.5", "opus-5-6", "opus 5.6")):
        return 0.20
    if any(k in haystack for k in ("sonnet-5-5", "sonnet 5.5", "sonnet-5-6", "sonnet 5.6")):
        return 0.10  # Official Sonnet 5.5 / 5.6 cache-read rate
    return input_rate * 0.10


def calculate_cost(input_tokens, output_tokens, cache_creation, cache_read,
                   model_name="Unknown", model_id="",
                   cache_creation_5m=None, cache_creation_1h=None, fast=False,
                   prompt_tokens=None):
    """Estimate cost in USD from token usage.

    Rates are USD per million tokens (Anthropic public pricing snapshot, 2026).
    Cache multipliers (relative to base input rate):
        5m cache write = 1.25x   |   1h cache write = 2.00x   |   cache read = 0.10x

    Args:
        input_tokens, output_tokens: base usage counts.
        cache_creation: total cache-creation tokens (5m + 1h combined). Used as a
            5m write when 5m/1h are not split — preserves legacy callers.
        cache_read: cache hit tokens.
        model_name, model_id: from Claude Code stdin (display_name / id).
        cache_creation_5m, cache_creation_1h: if provided, override `cache_creation`
            and bill 5m/1h separately. When only one is given, the other defaults
            to 0; when both are None, the legacy `cache_creation` path is used.
        fast: the turn ran in fast mode (usage.speed == "fast").
        prompt_tokens: known input length of ONE request, including fresh input,
            cache writes and cache reads (not output or session totals). Haiku
            5.5 uses the over-100K price when this is unknown, as a conservative
            estimate rather than guessing a cheap tier from incomplete data.
    """
    input_rate, output_rate = _resolve_model_rates(model_name, model_id, prompt_tokens)
    cache_5m_rate = input_rate * 1.25
    cache_1h_rate = input_rate * 2.00
    cache_read_rate = _cache_read_rate(model_name, model_id, input_rate)

    if cache_creation_5m is not None or cache_creation_1h is not None:
        c5 = cache_creation_5m or 0
        c1 = cache_creation_1h or 0
        cache_write_cost = (c5 / 1_000_000) * cache_5m_rate + (c1 / 1_000_000) * cache_1h_rate
    else:
        # Legacy: treat all cache creation as 5m writes (matches pre-2026 behavior).
        cache_write_cost = (cache_creation / 1_000_000) * cache_5m_rate

    input_cost = (input_tokens / 1_000_000) * input_rate
    output_cost = (output_tokens / 1_000_000) * output_rate
    cache_read_cost = (cache_read / 1_000_000) * cache_read_rate

    total = input_cost + output_cost + cache_write_cost + cache_read_cost
    if fast:
        total *= _fast_mode_multiplier(model_name, model_id)
    return total

def format_cost(cost):
    """Format cost for display"""
    if cost < 0.01:
        return f"${cost:.4f}"
    elif cost < 1:
        return f"${cost:.3f}"
    else:
        return f"${cost:.2f}"


def _apply_metered_entry(state, entry):
    """Maintain the same latest-human-turn cost as the original full scan.

    Store totals and response IDs only, never conversation text. Dedup state is
    scoped to a human turn and survives redraws / appended content blocks.
    """
    message = entry.get('message') if isinstance(entry.get('message'), dict) else {}
    if entry.get('type') == 'user' and not entry.get('isMeta'):
        content = message.get('content')
        is_human = isinstance(content, str) or (
            isinstance(content, list) and not any(
                isinstance(block, dict) and block.get('type') == 'tool_result'
                for block in content
            )
        )
        if is_human:
            if state['metered_cost'] > 0:
                state['previous_metered_cost'] = state['metered_cost']
            state['metered_cost'] = 0.0
            state['metered_ids'] = {}
        return
    if entry.get('type') != 'assistant':
        return
    model = message.get('model') or ''
    usage = entry.get('usage') or message.get('usage')
    if not usage or not is_metered_usage(model, usage):
        return
    message_id = message.get('id') or entry.get('uuid')
    request_id = entry.get('requestId')
    if message_id and request_id:
        key = f"{message_id}:{request_id}"
        if key in state['metered_ids']:
            return
        state['metered_ids'][key] = True
    state['metered_cost'] += _metered_usage_cost(model, usage)


def calculate_metered_cost_from_transcript(transcript_path):
    """Return latest-turn metered cost without rescanning previous records.

    A new human prompt resets the turn; tool results and meta messages don't.
    Before the new turn incurs spend, preserve the previous completed amount.
    The token-stat reader updates the same cache first during normal rendering,
    so this call normally reads cached totals only. Unreadable input is None.
    """
    if not transcript_path:
        return None
    state = _read_transcript_stats(transcript_path)
    if state is None:
        return None
    return state['metered_cost'] if state['metered_cost'] > 0 else state['previous_metered_cost']


# advisor_message イテレーション (flat usage に含まれない別モデル分) を従量コストへ
# 加算するか。extra usage クレジットで advisor 分が課金されるか実証が取れるまで除外。
# 検証手順は docs/MODEL_UPDATE_CHECKLIST.md §2.6
_INCLUDE_ADVISOR_ITERATIONS = False


def _advisor_iterations(usage):
    """usage.iterations のうち advisor_message 型を返す。

    flat usage は message 型イテレーションの合計と一致する (実測 277/277)。
    advisor_message だけが flat に含まれず、親と別モデル (例: fable-5 配下の
    opus-4-8) で動く。不変条件 flat == sum(message型) が崩れていたら、CC が
    advisor を flat に畳み込んだとみなし空を返す (二重計上防止)。"""
    iterations = usage.get('iterations') if isinstance(usage, dict) else None
    if not isinstance(iterations, list):
        return []
    advisors = [i for i in iterations
                if isinstance(i, dict) and i.get('type') == 'advisor_message']
    if not advisors:
        return []
    msg_iters = [i for i in iterations
                 if isinstance(i, dict) and i.get('type') == 'message']
    for field in ('input_tokens', 'output_tokens'):
        flat = usage.get(field, 0) or 0
        summed = sum((i.get(field, 0) or 0) for i in msg_iters)
        if flat != summed:
            return []
    return advisors


def _metered_usage_cost(model, usage):
    """1 メッセージ分の従量モデルコスト (非従量・usage なしは 0)。

    既知の制限: usage.server_tool_use (web_search $10/1k 等) は extra usage
    クレジットでの課金有無が未確認のため含めない。"""
    if not usage or not is_metered_usage(model, usage):
        return 0.0
    fast = usage.get('speed') == 'fast'
    _, cache_5m, cache_1h, cache_read = extract_cache_breakdown(usage)
    cost = calculate_cost(
        usage.get('input_tokens', 0) or 0,
        usage.get('output_tokens', 0) or 0,
        0,
        cache_read,
        model_name=model,
        cache_creation_5m=cache_5m,
        cache_creation_1h=cache_1h,
        fast=fast,
        prompt_tokens=_request_prompt_tokens(usage),
    )
    if _INCLUDE_ADVISOR_ITERATIONS:
        for it in _advisor_iterations(usage):
            _, a_5m, a_1h, a_read = extract_cache_breakdown(it)
            cost += calculate_cost(
                it.get('input_tokens', 0) or 0,
                it.get('output_tokens', 0) or 0,
                0,
                a_read,
                model_name=it.get('model') or model,
                cache_creation_5m=a_5m,
                cache_creation_1h=a_1h,
                prompt_tokens=_request_prompt_tokens(it),
            )
    return cost


def _metered_cost_from_messages(messages):
    """5h ブロックの message entry 群から従量モデル分のコストを積算する。

    entry は load_all_messages_chronologically() の dict (model/usage/uuid/requestId)。
    Line 1 (直前ターン) と同じ dedup・単価計算で、窓を 5h ブロックに変えたもの。
    """
    total = 0.0
    processed_hashes = set()
    for message in messages or []:
        if isinstance(message, tuple):
            message = message[1]
        if not isinstance(message, dict) or message.get('type') != 'assistant':
            continue
        message_id = message.get('message_id') or message.get('uuid')
        request_id = message.get('requestId')
        if message_id and request_id:
            unique_hash = f"{message_id}:{request_id}"
            if unique_hash in processed_hashes:
                continue
            processed_hashes.add(unique_hash)
        total += _metered_usage_cost(message.get('model'), message.get('usage'))
    return total

# ========================================
# RESPONSIVE DISPLAY MODE FORMATTERS
# ========================================

def shorten_model_name(model, tight=False):
    """モデル名を短縮形に変換

    tight=False: "Claude " 除去のみ → "Opus 4.6"
    tight=True: ファミリー名も短縮 → "Op4.6"
    display_name に生の model id が来る CC バージョンにも対応
    （"claude-fable-5[1m]" → "Fable 5"）
    """
    model = sanitize_display_text(model)
    import re
    # 生 model id 形式の正規化: "claude-opus-4-7[1m]" → "Opus 4.7", "claude-fable-5" → "Fable 5",
    # "claude-haiku-4-5-20251001" → "Haiku 4.5" (日付 suffix は捨てる)
    m = re.match(r'^claude-([a-z]+)-(\d+(?:-\d+)?)(?:-\d{8})?(?:\[\d+m\])?$', model, re.IGNORECASE)
    if m:
        family = m.group(1).capitalize()
        version = m.group(2).replace('-', '.')
        model = f"{family} {version}"

    # "Claude " プレフィックスを除去
    name = re.sub(r'^Claude\s+', '', model, flags=re.IGNORECASE)

    # "(1M context)" "(200k context)" などのコンテキストサイズ suffix を除去
    name = re.sub(r'\s*\([\d.]+[kKmM]?\s+context\)', '', name).strip()

    # "3.5 Haiku" → "Haiku 3.5" に正規化（バージョンが前にある場合）
    m = re.match(r'^([\d.]+)\s+(Haiku|Sonnet|Opus|Fable)', name, re.IGNORECASE)
    if m:
        name = f"{m.group(2)} {m.group(1)}"

    if tight:
        # ファミリー名を短縮
        name = re.sub(r'Opus', 'Op', name, flags=re.IGNORECASE)
        name = re.sub(r'Sonnet', 'Son', name, flags=re.IGNORECASE)
        name = re.sub(r'Haiku', 'Hai', name, flags=re.IGNORECASE)
        name = re.sub(r'Fable', 'Fab', name, flags=re.IGNORECASE)
        # スペース除去 → "Op4.6", "Son4.5", "Hai3.5", "Fab5"
        name = name.replace(' ', '')

    return name

def should_show_reduced_context_badge(model, context_size):
    """Decide whether the `(200K)` badge should be shown next to the model name.

    A 1M window is the default for every current model family, so it carries
    no information. The badge marks the exception instead: a model that could
    run with 1M is running with 200K or less (a 4.6 model without `[1m]`, or
    CLAUDE_CODE_DISABLE_1M_CONTEXT). Haiku is 200K by design, so it is skipped.

    Pass context_size=None when stdin did not report it; a missing value must
    not be read as "200K".
    """
    if not context_size or context_size > 200000:
        return False
    return 'haiku' not in (model or '').lower()


_EFFORT_ABBR = {'low': 'lo', 'medium': 'med', 'high': 'hi', 'xhigh': 'xh', 'max': 'max'}


def format_model_badge(ctx, tight=False, include_context_badge=True):
    """`[Opus5.5·med⚡(200K)]` — model, effort, fast mode and reduced context.

    Everything after the model name is a modifier and is drawn in magenta,
    so `·med` reads as a setting rather than as part of the model name.
    """
    name = shorten_model_name(ctx['model'], tight=tight)
    modifiers = ""
    effort = _EFFORT_ABBR.get(ctx.get('effort') or '')
    if effort:
        modifiers += f"·{effort}"
    if ctx.get('fast_mode'):
        modifiers += "⚡"
    if include_context_badge and should_show_reduced_context_badge(
        f"{ctx['model']} {ctx.get('model_id', '')}", ctx.get('reported_context_size')
    ):
        modifiers += "(200K)"
    return f"{Colors.BRIGHT_YELLOW}[{name}{Colors.BRIGHT_MAGENTA}{modifiers}{Colors.BRIGHT_YELLOW}]{Colors.RESET}"


_PR_REVIEW_MARKS = {
    'approved': ('✓', 'BRIGHT_GREEN'),
    'changes_requested': ('✗', 'BRIGHT_RED'),
    'draft': ('✎', 'BRIGHT_WHITE'),
}


def format_pr_badge(pr):
    """`#17✓` from stdin `pr`; empty when no PR/MR is open."""
    if not isinstance(pr, dict) or not pr.get('number'):
        return ""
    mark, color = _PR_REVIEW_MARKS.get(pr.get('review_state') or '', ('', 'BRIGHT_WHITE'))
    return f"{getattr(Colors, color)}#{sanitize_display_text(pr['number'])}{mark}{Colors.RESET}"


def format_cache_badge(prompt_cache, now=None):
    """`🔥14:32` while the prompt cache is warm, `❄` once it has gone cold.

    Shows the local clock time the cache goes cold rather than the time left:
    with a 1h TTL every turn resets the countdown, so a remaining-minutes
    figure just sits at 60m while you work and tells you nothing.

    Claude Code re-runs the status line at `expires_at`, so the switch to `❄`
    lands on time even without a refresh tick. Empty until caching is seen.
    """
    if not isinstance(prompt_cache, dict):
        return ""
    now = time.time() if now is None else now
    expires_at = prompt_cache.get('expires_at')
    if prompt_cache.get('warm') and expires_at and expires_at > now:
        cold_at = time.strftime('%H:%M', time.localtime(expires_at))
        return f"{Colors.BRIGHT_WHITE}🔥{cold_at}{Colors.RESET}"
    if prompt_cache.get('caching_observed'):
        return f"{Colors.BRIGHT_BLUE}❄{Colors.RESET}"
    return ""

def is_metered_model(model, model_id=""):
    """従量課金 (usage credits) で請求されるモデルか。

    Fable をローカルの API 相当コスト見積りの対象とする。
    サブスク包含の有無はプラン・座席に依存し、トークン記録からは判定できない。
    この分類は usage credits の実際の引き落としを保証するものではない。
    """
    haystack = f"{model} {model_id}".lower()
    return 'fable' in haystack

def is_metered_usage(model, usage):
    """このメッセージが usage credits で請求されるか。

    従量モデル (Fable) に加え、fast mode のターンはサブスク枠ではなく
    usage credits から引かれる (モデルが Opus でも)。"""
    fast = isinstance(usage, dict) and usage.get('speed') == 'fast'
    return fast or is_metered_model(model or '')

def truncate_text(text, max_len):
    """テキストを最大長で切り詰め、...を追加"""
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[:max_len-3] + "..."

def build_line1_parts(ctx, max_branch_len=20, max_dir_len=None,
                      include_errors=True, include_cost=True,
                      include_extra=True,
                      tight_model=False, include_context_badge=True,
                      include_dir=True, include_pr=True, include_cache=True):
    """Line 1の各パーツを構築する

    Args:
        ctx: コンテキスト辞書
        max_branch_len: ブランチ名の最大長（デフォルト20、Noneで無制限）
        max_dir_len: ディレクトリ名の最大長（Noneで無制限）
        include_errors: エラー数を含めるか
        include_cost: 従量コスト（従量モデル使用時のみ実表示）を含めるか
        include_extra: Ext (月次クレジット消化) を含めるか。コストより長いので
            縮退時はこちらを先に落とす
        tight_model: モデル名を超短縮形式にするか（Op4.6など）
        include_context_badge: (200K) バッジ（1M 対応モデルが 200K 以下で動いている時のみ）を表示するか
        include_dir: ディレクトリを含めるか
        include_pr: 開いている PR/MR の番号とレビュー状態を含めるか
        include_cache: prompt cache の残り時間 / 冷えた印を含めるか

    Returns:
        list: Line 1のパーツのリスト
    """
    parts = []
    metered = ctx.get('metered', False)

    # Model (normal or tight) + effort / fast / (200K) — 従量モデルもバッジなし (💰/Ext の存在がサイン)
    parts.append(format_model_badge(ctx, tight=tight_model, include_context_badge=include_context_badge))

    # Directory (before git branch)
    if include_dir:
        dir_name = sanitize_display_text(ctx['current_dir'])
        if max_dir_len and len(dir_name) > max_dir_len:
            dir_name = truncate_text(dir_name, max_dir_len)
        parts.append(f"{Colors.BRIGHT_CYAN}📁 {dir_name}{Colors.RESET}")

    # Git branch (no untracked files count)
    if ctx['git_branch']:
        branch = sanitize_display_text(ctx['git_branch'])
        if max_branch_len and len(branch) > max_branch_len:
            branch = truncate_text(branch, max_branch_len)
        git_display = f"{Colors.BRIGHT_GREEN}🌿 {branch}"
        if ctx['modified_files'] is None:
            git_display += f" {Colors.BRIGHT_YELLOW}M?"
        elif ctx['modified_files'] > 0:
            git_display += f" {Colors.BRIGHT_YELLOW}M{ctx['modified_files']}"
        git_display += Colors.RESET
        parts.append(git_display)

    # Open PR / MR
    if include_pr:
        pr_badge = format_pr_badge(ctx.get('pr'))
        if pr_badge:
            parts.append(pr_badge)

    # Errors
    if include_errors and ctx['error_count'] > 0:
        parts.append(f"{Colors.BRIGHT_RED}⚠️ {ctx['error_count']}{Colors.RESET}")

    # Cost — 従量モデル使用時のみ。直前ターンの従量実費 + Ext (月次クレジット消化)
    if include_cost and metered:
        metered_cost = ctx.get('metered_cost') or 0
        if metered_cost > 0:
            parts.append(f"{Colors.BRIGHT_YELLOW}{format_cost(metered_cost)}{Colors.RESET}")
        extra = ctx.get('extra_usage') if include_extra else None
        if extra and extra.get('is_enabled'):
            used_val = (extra.get('used_credits', 0) or 0) / 100
            limit_val = (extra.get('monthly_limit', 0) or 0) / 100
            if limit_val > 0:
                pct = int(used_val / limit_val * 100)
                pct_color = _get_utilization_color(pct)
                parts.append(
                    f"{Colors.BRIGHT_YELLOW}Ext{Colors.RESET} {pct_color}{pct}%{Colors.RESET} "
                    f"{Colors.BRIGHT_WHITE}${used_val:.2f}/${limit_val:.0f}{Colors.RESET}"
                )

    # Prompt cache: time left before it goes cold
    if include_cache:
        cache_badge = format_cache_badge(ctx.get('prompt_cache'))
        if cache_badge:
            parts.append(cache_badge)

    return parts

DEAD_AGENTS_FILE = Path('/tmp/tproj-dead-agents')
DEAD_AGENTS_MAX_BYTES = 16 * 1024


def get_dead_agents():
    """Read a bounded, same-user regular file from the legacy watcher path.

    The shared temporary directory is not trusted. Validate the open file
    descriptor and use nonblocking/no-follow flags so a FIFO or symlink cannot
    stall a redraw or make us read a different user's data.
    """
    try:
        before = DEAD_AGENTS_FILE.lstat()
        if not stat.S_ISREG(before.st_mode):
            return []
        flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(DEAD_AGENTS_FILE, flags)
        with os.fdopen(fd, 'rb') as f:
            info = os.fstat(f.fileno())
            if ((info.st_dev, info.st_ino) != (before.st_dev, before.st_ino)
                    or not stat.S_ISREG(info.st_mode) or info.st_size > DEAD_AGENTS_MAX_BYTES):
                return []
            if hasattr(os, 'geteuid') and info.st_uid != os.geteuid():
                return []
            if info.st_mode & 0o022:
                return []
            raw = f.read(DEAD_AGENTS_MAX_BYTES + 1)
        if len(raw) > DEAD_AGENTS_MAX_BYTES:
            return []
        agents = [sanitize_display_text(line).strip() for line in raw.decode('utf-8', errors='replace').splitlines()]
        return [name for name in agents if name]
    except (OSError, ValueError):
        return []

def format_agent_line(ctx, agent_name):
    """Agent Teams teammate: single-line status"""
    parts = []

    # Agent name
    parts.append(f"{Colors.BRIGHT_MAGENTA}\U0001F916 {sanitize_display_text(agent_name)}{Colors.RESET}")

    # Model
    model_name = shorten_model_name(ctx['model'])
    parts.append(f"{Colors.BRIGHT_YELLOW}[{model_name}]{Colors.RESET}")

    # Compact percentage
    parts.append(f"{ctx['percentage']}%")

    # Cost (no emoji)
    if ctx['session_cost'] > 0:
        parts.append(f"${ctx['session_cost']:.2f}")

    return " | ".join(parts)

def format_output_full(ctx, terminal_width=None):
    """Full mode (>= 55 chars): 4行・全項目・装飾あり・グラフ幅可変

    Example (width >= 68):
    [Son4] | 📁 statusline | 🌿 main M2 | +201/-49 | $1.23
    Context: ████████▒▒▒▒▒▒▒ [58%] 91.8K/200.0K ♻️ 99%
    Session: █▇▁▁▂▄▁▁▁▁▁▁▁▁▁▁▁▁▁▁ 1h27m/5h, 40.3M token(462K t/m) (3am-8am)
    Weekly:  ████████████▒▒▒▒▒▒▒▒ [64%] 32m, Extra: 7% $3.59/$50

    Example (width 60-67):
    [Son4] | 📁 statusline | 🌿 main M2
    Context: ████▒▒▒▒▒ [58%] 91.8K/200.0K ♻️ 99%
    Session: █▇▁▁▂▄▁▁▁ 1h27m/5h, 40.3M token (3am-8am)
    Weekly:  ████████▒▒ [64%] 32m, Extra: 7% $3.59/$50

    Args:
        ctx: コンテキスト辞書
        terminal_width: ターミナル幅（Noneの場合は自動取得）
    """
    lines = []

    # Line 1: Model/Git/Dir/Messages (with dynamic length adjustment)
    # Or schedule display if --schedule is enabled (time-based swap)
    if terminal_width is None:
        terminal_width = get_terminal_width()

    # Determine graph width: smoothly scale with terminal width
    # Non-graph content of longest line (L3 Session with exact-minute range
    # and metered cost) is ~44 chars + margin,
    # so graph_width = terminal_width - 47, clamped to [8, 20]
    graph_width = min(20, max(8, terminal_width - 47))

    if ctx['show_line1']:
        # Check if we should show schedule line (swap with Line1)
        show_schedule_now = False
        schedule_line = None
        if ctx.get('show_schedule'):
            is_schedule_turn = (int(time.time()) // SCHEDULE_SWAP_INTERVAL) % 2 == 1
            if is_schedule_turn:
                event = get_next_event()
                if event:
                    schedule_line = format_schedule_line(event, terminal_width)
                    if schedule_line:
                        show_schedule_now = True

        if show_schedule_now and schedule_line:
            lines.append(schedule_line)
        else:
            # Normal Line 1: progressive shrinking by priority
            #
            # 優先度（高→低）: モデル(effort/⚡含む) > 従量コスト > ブランチ > git status > 📁ディレクトリ > Ext > ⚠️エラー > (200K)バッジ > PR > cache
            # 従量コストは実費の警告なので最後まで落とさない。長い Ext を先に落とす
            #
            # 段階:
            #  1. 全要素（ブランチ15文字）
            #  2. ⚠️エラー・cache 削除・モデル名短縮
            #  3. PR 削除・ブランチ12・ディレクトリ12に短縮
            #  4. Ext 削除・ブランチ10・ディレクトリ10・(200K)バッジ削除
            #  5. 📁ディレクトリ削除（ブランチのほうが重要）
            #  6. セパレータ " | " → " "（compact風）
            shrink_steps = [
                # (separator, build_line1_parts kwargs)
                (" | ", dict(max_branch_len=15)),
                (" | ", dict(include_errors=False, include_cache=False, tight_model=True, max_branch_len=15)),
                (" | ", dict(include_errors=False, include_cache=False, include_pr=False, tight_model=True,
                             max_branch_len=12, max_dir_len=12)),
                (" | ", dict(include_extra=False, include_errors=False, include_cache=False, include_pr=False,
                             tight_model=True, max_branch_len=10, max_dir_len=10, include_context_badge=False)),
                (" | ", dict(include_extra=False, include_errors=False, include_cache=False, include_pr=False,
                             include_dir=False, tight_model=True, max_branch_len=10, include_context_badge=False)),
                (" ",   dict(include_extra=False, include_errors=False, include_cache=False, include_pr=False,
                             include_dir=False, tight_model=True, max_branch_len=8, include_context_badge=False)),
            ]
            for sep, kwargs in shrink_steps:
                line1_parts = build_line1_parts(ctx, **kwargs)
                line1 = sep.join(line1_parts)
                emoji_margin = 2  # emoji幅のターミナル差異を吸収
                if get_display_width(line1) <= terminal_width - emoji_margin:
                    break
            lines.append(line1)

    # Line 2: Compact tokens
    if ctx['show_line2']:
        line2_parts = []
        percentage = ctx['percentage']
        compact_display = format_token_count(ctx['compact_tokens'])
        percentage_color = get_percentage_color(percentage)

        if percentage >= 85:
            title_color = f"{Colors.BG_RED}{Colors.BRIGHT_WHITE}{Colors.BOLD}"
            percentage_display = f"{Colors.BG_RED}{Colors.BRIGHT_WHITE}{Colors.BOLD}[{percentage}%]{Colors.RESET}"
            compact_label = f"{title_color}Context:{Colors.RESET}"
        else:
            compact_label = f"{Colors.BRIGHT_CYAN}Context:{Colors.RESET}"
            percentage_display = f"{percentage_color}{Colors.BOLD}[{percentage}%]{Colors.RESET}"

        line2_parts.append(compact_label)
        line2_parts.append(get_progress_bar(percentage, width=graph_width))
        line2_parts.append(percentage_display)
        denom = ctx['context_size']
        line2_parts.append(f"{Colors.BRIGHT_WHITE}{compact_display}/{format_token_count(denom)}{Colors.RESET}")

        if ctx['cache_ratio'] >= 50:
            line2_parts.append(f"{Colors.BRIGHT_GREEN}♻️ {int(ctx['cache_ratio'])}% cached{Colors.RESET}")

        lines.append(" ".join(line2_parts))

    # Line 3: Session (sparkline + 5h utilization + tokens + API time range)
    if ctx['show_line3']:
        if ctx['session_duration'] or ctx.get('api_session_range'):
            line3_parts = []
            line3_parts.append(f"{Colors.BRIGHT_CYAN}Session:{Colors.RESET}")
            # Use burn sparkline instead of progress bar
            if ctx['burn_timeline']:
                sparkline = create_sparkline(ctx['burn_timeline'], width=graph_width, current_pos=ctx.get('burn_current_pos'), future_style="bar")
                line3_parts.append(sparkline)
            else:
                line3_parts.append(get_progress_bar(ctx['block_progress'], width=graph_width, show_current_segment=True))
            # 5-hour utilization from API
            if ctx.get('five_hour_utilization') is not None:
                util = int(ctx['five_hour_utilization'])
                util_color = _get_utilization_color(util)
                line3_parts.append(f"{util_color}[{util}%]{Colors.RESET}")
            # Token count (without burn rate)
            if ctx['block_tokens'] > 0:
                tokens_display = format_token_count_short(ctx['block_tokens'])
                line3_parts.append(f"{Colors.BRIGHT_WHITE}{tokens_display} token{Colors.RESET}")
            # Time range from API
            if ctx.get('api_session_range'):
                start, end = ctx['api_session_range']
                line3_parts.append(f"{Colors.BRIGHT_GREEN}({start}-{end}){Colors.RESET}")
            # 従量モデル使用中: この 5h ブロックの従量分コスト
            block_cost = ctx.get('block_metered_cost') or 0
            if ctx.get('metered') and block_cost > 0:
                line3_parts.append(f"{Colors.BRIGHT_YELLOW}${block_cost:.0f}{Colors.RESET}")
            lines.append(" ".join(line3_parts))
        else:
            lines.append(f"{Colors.BRIGHT_CYAN}Session:{Colors.RESET} --")

    # Line 4: Weekly usage
    if ctx['show_line4']:
        if ctx.get('weekly_line'):
            if graph_width != 20 and ctx.get('ratelimit_data'):
                # Regenerate weekly line with narrower graph width
                weekly_line = get_weekly_line(ctx['ratelimit_data'], ctx.get('weekly_timeline'),
                                             sparkline_width=graph_width,
                                             metered_cost=ctx.get('weekly_metered_cost') if ctx.get('metered') else None)
                if weekly_line:
                    lines.append(weekly_line)
                else:
                    lines.append(ctx['weekly_line'])
            else:
                lines.append(ctx['weekly_line'])
        else:
            lines.append(f"{Colors.BRIGHT_CYAN}Weekly: {Colors.RESET} --")

    return lines

def format_output_compact(ctx):
    """Compact mode (35-54 chars): 4行・ラベル短縮・装飾削減

    Example:
    [Son4] main M2+1 statusline 💬254
    C: ████████▒▒▒ [58%] 91K/160K
    S: ███▒▒▒▒▒▒▒▒ [25%] 1h15m/5h
    B: ▁▂▃▄▅▆▇█▇▆▅ 14M
    """
    lines = []

    # Line 1: Shortened model/git/dir (or schedule swap)
    if ctx['show_line1']:
        schedule_shown = False
        if ctx.get('show_schedule'):
            is_schedule_turn = (int(time.time()) // SCHEDULE_SWAP_INTERVAL) % 2 == 1
            if is_schedule_turn:
                event = get_next_event()
                if event:
                    schedule_line = format_schedule_line(event, get_terminal_width())
                    if schedule_line:
                        lines.append(schedule_line)
                        schedule_shown = True

        if not schedule_shown:
            line1_parts = []
            line1_parts.append(format_model_badge(ctx, tight=True))

            line1_parts.append(f"{Colors.BRIGHT_CYAN}{sanitize_display_text(ctx['current_dir'])}{Colors.RESET}")

            if ctx['git_branch']:
                branch = sanitize_display_text(ctx['git_branch'])
                if len(branch) > 10:
                    branch = truncate_text(branch, 10)
                git_display = f"{Colors.BRIGHT_GREEN}{branch}"
                if ctx['modified_files'] is None:
                    git_display += " M?"
                elif ctx['modified_files'] > 0:
                    git_display += f" M{ctx['modified_files']}"
                if ctx['untracked_files'] is not None and ctx['untracked_files'] > 0:
                    git_display += f"+{ctx['untracked_files']}"
                git_display += Colors.RESET
                line1_parts.append(git_display)

            pr_badge = format_pr_badge(ctx.get('pr'))
            if pr_badge:
                line1_parts.append(pr_badge)

            if ctx.get('metered') and (ctx.get('metered_cost') or 0) > 0:
                metered_cost = ctx['metered_cost']
                line1_parts.append(f"{Colors.BRIGHT_YELLOW}{format_cost(metered_cost)}{Colors.RESET}")

            lines.append(" ".join(line1_parts))

    # Line 2: Compact tokens (shortened)
    if ctx['show_line2']:
        percentage = ctx['percentage']
        compact_display = format_token_count_short(ctx['compact_tokens'])
        denom = ctx['context_size']
        threshold_display = format_token_count_short(denom)
        percentage_color = get_percentage_color(percentage)

        line2 = f"{Colors.BRIGHT_CYAN}C:{Colors.RESET} {get_progress_bar(percentage, width=12)} "
        line2 += f"{percentage_color}[{percentage}%]{Colors.RESET} "
        line2 += f"{Colors.BRIGHT_WHITE}{compact_display}/{threshold_display}{Colors.RESET}"
        lines.append(line2)

    # Line 3: Session (shortened with sparkline + utilization% + time range)
    if ctx['show_line3']:
        if ctx['session_duration'] or ctx.get('api_session_range'):
            # Shrink the sparkline before letting the cost tail clip
            for spark_width in (12, 8):
                if ctx['burn_timeline']:
                    sparkline = create_sparkline(ctx['burn_timeline'], width=spark_width, current_pos=ctx.get('burn_current_pos'), future_style="bar")
                    line3 = f"{Colors.BRIGHT_CYAN}S:{Colors.RESET} {sparkline} "
                else:
                    line3 = f"{Colors.BRIGHT_CYAN}S:{Colors.RESET} {get_progress_bar(ctx['block_progress'], width=spark_width)} "
                if ctx.get('five_hour_utilization') is not None:
                    util = int(ctx['five_hour_utilization'])
                    util_color = _get_utilization_color(util)
                    line3 += f"{util_color}[{util}%]{Colors.RESET}"
                if ctx.get('api_session_range'):
                    start, end = ctx['api_session_range']
                    line3 += f" {Colors.BRIGHT_GREEN}({start}-{end}){Colors.RESET}"
                block_cost = ctx.get('block_metered_cost') or 0
                if ctx.get('metered') and block_cost > 0:
                    line3 += f" {Colors.BRIGHT_YELLOW}${block_cost:.0f}{Colors.RESET}"
                if get_display_width(line3) <= get_terminal_width():
                    break
            lines.append(line3)
        else:
            lines.append(f"{Colors.BRIGHT_CYAN}S:{Colors.RESET} --")

    # Line 4: Weekly (shortened with remaining time)
    if ctx['show_line4']:
        if ctx.get('weekly_line'):
            rl = ctx.get('ratelimit_data')
            if rl and rl.get('seven_day'):
                seven_day = rl.get('seven_day') or {}
                util = seven_day.get('utilization', 0)
                util_color = _get_utilization_color(util)
                wt = ctx.get('weekly_timeline')
                if wt and any(v > 0 for v in wt):
                    spark = create_sparkline(wt, width=12, current_pos=ctx.get('weekly_current_pos'))
                    line4 = f"{Colors.BRIGHT_CYAN}W:{Colors.RESET} {spark} {util_color}[{int(util)}%]{Colors.RESET}"
                else:
                    line4 = f"{Colors.BRIGHT_CYAN}W:{Colors.RESET} {get_progress_bar(util, width=12)} {util_color}[{int(util)}%]{Colors.RESET}"
                # Add remaining time (e.g. "6d10h07m")
                resets_at_str = seven_day.get('resets_at')
                if resets_at_str:
                    try:
                        resets_at = datetime.fromisoformat(resets_at_str)
                        remaining_s = max(0, (resets_at - datetime.now(timezone.utc)).total_seconds())
                        if remaining_s < 3600:
                            line4 += f" {Colors.BRIGHT_WHITE}{int(remaining_s / 60)}m{Colors.RESET}"
                        elif remaining_s < 86400:
                            h = int(remaining_s / 3600)
                            m = int((remaining_s % 3600) / 60)
                            line4 += f" {Colors.BRIGHT_WHITE}{h}h{m:02d}m{Colors.RESET}"
                        else:
                            d = int(remaining_s / 86400)
                            h = int((remaining_s % 86400) / 3600)
                            m = int((remaining_s % 3600) / 60)
                            line4 += f" {Colors.BRIGHT_WHITE}{d}d{h}h{m:02d}m{Colors.RESET}"
                    except (ValueError, TypeError):
                        pass
                weekly_cost = ctx.get('weekly_metered_cost') or 0
                if ctx.get('metered') and weekly_cost > 0:
                    line4 += f" {Colors.BRIGHT_YELLOW}${weekly_cost:.0f}{Colors.RESET}"
                lines.append(line4)
            else:
                lines.append(ctx['weekly_line'])
        else:
            lines.append(f"{Colors.BRIGHT_CYAN}W:{Colors.RESET} --")

    return lines

def format_output_tight(ctx):
    """Tight mode (45-54 chars): 4行維持・さらに短縮

    Example:
    [Son4.5] main M1+5
    C: ████████ [58%] 91K
    S: ███░░░░░ [25%] 1h15m
    B: ▁▂▃▄▅▆▇█ 14M
    """
    lines = []

    # Line 1: Model, branch (ultra short) or schedule swap
    if ctx['show_line1']:
        schedule_shown = False
        if ctx.get('show_schedule'):
            is_schedule_turn = (int(time.time()) // SCHEDULE_SWAP_INTERVAL) % 2 == 1
            if is_schedule_turn:
                event = get_next_event()
                if event:
                    schedule_line = format_schedule_line(event, get_terminal_width())
                    if schedule_line:
                        lines.append(schedule_line)
                        schedule_shown = True

        if not schedule_shown:
            line1_parts = []
            line1_parts.append(format_model_badge(ctx, tight=True))

            if ctx['git_branch']:
                branch = sanitize_display_text(ctx['git_branch'])
                if len(branch) > 10:
                    branch = truncate_text(branch, 10)
                git_display = f"{Colors.BRIGHT_GREEN}{branch}"
                if ctx['modified_files'] is None:
                    git_display += " M?"
                elif ctx['modified_files'] > 0 or ctx['untracked_files'] > 0:
                    git_display += f" M{ctx['modified_files']}+{ctx['untracked_files']}"
                git_display += Colors.RESET
                line1_parts.append(git_display)

            if ctx.get('metered') and (ctx.get('metered_cost') or 0) > 0:
                line1_parts.append(f"{Colors.BRIGHT_YELLOW}{format_cost(ctx['metered_cost'])}{Colors.RESET}")

            lines.append(" ".join(line1_parts))

    # Line 2: Compact tokens (ultra short)
    if ctx['show_line2']:
        percentage = ctx['percentage']
        compact_display = format_token_count_short(ctx['compact_tokens'])
        percentage_color = get_percentage_color(percentage)

        line2 = f"{Colors.BRIGHT_CYAN}C:{Colors.RESET} {get_progress_bar(percentage, width=8)} "
        line2 += f"{percentage_color}[{percentage}%]{Colors.RESET} {Colors.BRIGHT_WHITE}{compact_display}{Colors.RESET}"
        lines.append(line2)

    # Line 3: Session (ultra short with sparkline + utilization%)
    if ctx['show_line3']:
        if ctx['session_duration'] or ctx.get('api_session_range'):
            # Shrink the sparkline before letting the time range clip
            for spark_width in (8, 5):
                if ctx['burn_timeline']:
                    sparkline = create_sparkline(ctx['burn_timeline'], width=spark_width, current_pos=ctx.get('burn_current_pos'), future_style="bar")
                    line3 = f"{Colors.BRIGHT_CYAN}S:{Colors.RESET} {sparkline} "
                else:
                    line3 = f"{Colors.BRIGHT_CYAN}S:{Colors.RESET} {get_progress_bar(ctx['block_progress'], width=spark_width)} "
                if ctx.get('five_hour_utilization') is not None:
                    util = int(ctx['five_hour_utilization'])
                    util_color = _get_utilization_color(util)
                    line3 += f"{util_color}[{util}%]{Colors.RESET}"
                if ctx.get('api_session_range'):
                    start, end = ctx['api_session_range']
                    line3 += f" {Colors.BRIGHT_GREEN}({start}-{end}){Colors.RESET}"
                if get_display_width(line3) <= get_terminal_width():
                    break
            lines.append(line3)
        else:
            lines.append(f"{Colors.BRIGHT_CYAN}S:{Colors.RESET} --")

    # Line 4: Weekly (ultra short with remaining time)
    if ctx['show_line4']:
        if ctx.get('weekly_line'):
            rl = ctx.get('ratelimit_data')
            if rl and rl.get('seven_day'):
                seven_day = rl.get('seven_day') or {}
                util = seven_day.get('utilization', 0)
                util_color = _get_utilization_color(util)
                wt = ctx.get('weekly_timeline')
                if wt and any(v > 0 for v in wt):
                    spark = create_sparkline(wt, width=8, current_pos=ctx.get('weekly_current_pos'))
                    line4 = f"{Colors.BRIGHT_CYAN}W:{Colors.RESET} {spark} {util_color}[{int(util)}%]{Colors.RESET}"
                else:
                    line4 = f"{Colors.BRIGHT_CYAN}W:{Colors.RESET} {get_progress_bar(util, width=8)} {util_color}[{int(util)}%]{Colors.RESET}"
                # Add remaining time (e.g. "6d10h07m")
                resets_at_str = seven_day.get('resets_at')
                if resets_at_str:
                    try:
                        resets_at = datetime.fromisoformat(resets_at_str)
                        remaining_s = max(0, (resets_at - datetime.now(timezone.utc)).total_seconds())
                        if remaining_s < 3600:
                            line4 += f" {Colors.BRIGHT_WHITE}{int(remaining_s / 60)}m{Colors.RESET}"
                        elif remaining_s < 86400:
                            h = int(remaining_s / 3600)
                            m = int((remaining_s % 3600) / 60)
                            line4 += f" {Colors.BRIGHT_WHITE}{h}h{m:02d}m{Colors.RESET}"
                        else:
                            d = int(remaining_s / 86400)
                            h = int((remaining_s % 86400) / 3600)
                            m = int((remaining_s % 3600) / 60)
                            line4 += f" {Colors.BRIGHT_WHITE}{d}d{h}h{m:02d}m{Colors.RESET}"
                    except (ValueError, TypeError):
                        pass
                lines.append(line4)
            else:
                lines.append(ctx['weekly_line'])
        else:
            lines.append(f"{Colors.BRIGHT_CYAN}W:{Colors.RESET} --")

    return lines

def format_output_minimal(ctx, terminal_width):
    """Minimal 1-line mode for short terminal heights (<= 8 lines)

    Example:
    Cpt58% 91K/160K ♻99%
    """
    # Schedule swap: show calendar instead of normal minimal line
    if ctx.get('show_schedule'):
        is_schedule_turn = (int(time.time()) // SCHEDULE_SWAP_INTERVAL) % 2 == 1
        if is_schedule_turn:
            event = get_next_event()
            if event:
                schedule_line = format_schedule_line(event, terminal_width)
                if schedule_line:
                    return [schedule_line]

    percentage = ctx['percentage']
    compact_display = format_token_count_short(ctx['compact_tokens'])
    denom = ctx['context_size']
    threshold_display = format_token_count_short(denom)
    percentage_color = get_percentage_color(percentage)

    parts = []
    parts.append(f"{percentage_color}Cpt{percentage}%{Colors.RESET}")
    parts.append(f"{Colors.BRIGHT_WHITE}{compact_display}/{threshold_display}{Colors.RESET}")

    line = " ".join(parts)

    # Add metered turn cost if it fits (\u5f93\u91cf\u30e2\u30c7\u30eb\u4f7f\u7528\u6642\u306e\u307f)
    if ctx.get('metered') and (ctx.get('metered_cost') or 0) > 0:
        cost_part = f" {Colors.BRIGHT_YELLOW}{format_cost(ctx['metered_cost'])}{Colors.RESET}"
        if get_display_width(line + cost_part) <= terminal_width:
            line += cost_part

    # Add cache ratio if it fits
    if ctx['cache_ratio'] >= 50:
        cache_part = f" {Colors.BRIGHT_GREEN}\u267b{int(ctx['cache_ratio'])}%{Colors.RESET}"
        if get_display_width(line + cache_part) <= terminal_width:
            line += cache_part

    return [line]


_SCHEDULE_HOOK_ACTIVE_CMD = "echo active > ~/.claude/.schedule_swap_state"
_SCHEDULE_HOOK_IDLE_CMD = "echo idle > ~/.claude/.schedule_swap_state"
_SCHEDULE_HOOK_EVENTS = (
    ('Stop', _SCHEDULE_HOOK_IDLE_CMD),
    ('UserPromptSubmit', _SCHEDULE_HOOK_ACTIVE_CMD),
    ('SessionStart', _SCHEDULE_HOOK_ACTIVE_CMD),
)


def _add_schedule_hooks(settings):
    """Add Stop + UserPromptSubmit + SessionStart hooks for schedule idle guard."""
    hooks = settings.setdefault('hooks', {})
    for event_name, cmd in _SCHEDULE_HOOK_EVENTS:
        bucket = hooks.setdefault(event_name, [])
        already_present = any(
            cmd in (h.get('command') or '')
            for entry in bucket
            for h in (entry.get('hooks') or [])
        )
        if not already_present:
            bucket.append({"hooks": [{"type": "command", "command": cmd}]})


def _verify_schedule_hooks(settings_path):
    """Re-parse settings.json after writing and assert all schedule hooks landed.

    Returns (ok: bool, missing: list[str]). Used by install paths to catch
    cases where the JSON write succeeded but the schema doesn't look right.
    """
    try:
        with open(settings_path, encoding='utf-8') as f:
            parsed = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        return False, [f'unreadable: {exc}']

    hooks = parsed.get('hooks') or {}
    missing = []
    for event_name, cmd in _SCHEDULE_HOOK_EVENTS:
        bucket = hooks.get(event_name) or []
        found = any(
            cmd in (h.get('command') or '')
            for entry in bucket
            for h in (entry.get('hooks') or [])
        )
        if not found:
            missing.append(f'{event_name}:{cmd}')
    return (not missing), missing


def do_setup(script_path=None):
    """Configure Claude Code to run this installation with the current Python."""
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(exist_ok=True)
    settings_path = claude_dir / "settings.json"

    # A retired pip/brew ccsl may still be on PATH during migration. Always
    # configure the script being installed, not an unrelated PATH executable.
    import shlex
    argv = [sys.executable, str(Path(script_path or __file__).resolve())]
    command = subprocess.list2cmdline(argv) if os.name == 'nt' else shlex.join(argv)
    statusline_config = {"type": "command", "command": command, "padding": 0}

    settings = {}
    if settings_path.exists():
        try:
            with open(settings_path, encoding='utf-8') as f:
                settings = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"Settings were not changed: cannot read {settings_path}: {exc}", file=sys.stderr)
            return False
    if not isinstance(settings, dict):
        print(f"Settings were not changed: {settings_path} must contain a JSON object", file=sys.stderr)
        return False

    # Merge statusLine (preserve user customizations)
    existing_sl = settings.get('statusLine', {})
    if isinstance(existing_sl, dict):
        existing_sl.update(statusline_config)
        settings['statusLine'] = existing_sl
    else:
        settings['statusLine'] = statusline_config

    # Claude Code measures this interval in seconds, not milliseconds. Repair
    # the value emitted by older installers; preserve other explicit choices.
    status_line = settings['statusLine']
    if 'refreshInterval' not in status_line or status_line['refreshInterval'] == 5000:
        status_line['refreshInterval'] = 5

    # Add Stop hook for schedule idle guard
    _add_schedule_hooks(settings)

    # Write alongside the target and replace atomically so interrupted setup
    # cannot leave Claude Code with a truncated settings file.
    import tempfile
    destination = settings_path.resolve()
    fd, temporary = tempfile.mkstemp(dir=str(destination.parent), suffix='.json.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(settings, f, indent=2, ensure_ascii=False)
            f.write('\n')
        os.replace(temporary, destination)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass

    ok, missing = _verify_schedule_hooks(settings_path)
    if not ok:
        print(f"WARNING: Schedule hooks not registered correctly: {', '.join(missing)}",
              file=sys.stderr)

    print(f"Settings updated: {settings_path}")

    # Setup changes the command only. Keep opt-out, active updater locks, and
    # rollback backups intact; they belong to the user's update policy/state.
    print(f"\nccsl {__version__} configured successfully.")
    print("Restart Claude Code to see the status line.")
    print(f"Test: echo '{{\"session_id\":\"test\"}}' | {command} --show all")
    return True


def main():
    # Force line-buffered stdout to prevent partial output when piped to Claude Code
    # Without this, Python uses block buffering for pipes, causing intermittent display issues
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except AttributeError:
        pass  # Python < 3.7

    # Parse command line arguments
    parser = argparse.ArgumentParser(description='Claude Code statusline with configurable output', add_help=False)
    parser.add_argument('--show', type=str, help='Lines to show: 1,2,3,4 or all (default: use config settings)')
    parser.add_argument('--schedule', action='store_true', help='Show next calendar event (requires gog command)')
    parser.add_argument('--update', action='store_true', help='Check for updates now')
    parser.add_argument('--self-update', action='store_true', dest='self_update', help=argparse.SUPPRESS)
    parser.add_argument('--rollback', action='store_true', help='Rollback to previous version')
    parser.add_argument('--setup', action='store_true', help='Configure Claude Code to use this statusline')
    parser.add_argument('--version', action='store_true', help='Show version')
    parser.add_argument('--help', action='store_true', help='Show help')

    # Initialize args with default values first
    args = argparse.Namespace(show=None, schedule=False, update=False, self_update=False, rollback=False, setup=False, version=False, help=False)

    # Parse arguments, but don't exit on failure (for stdin compatibility)
    try:
        args, _ = parser.parse_known_args()
    except:
        # Keep the default args initialized above
        pass
    
    # Handle version
    if args.version:
        print(f"ccsl {__version__}")
        return

    # Handle help
    if args.help:
        print(f"ccsl {__version__} - Claude Code Status Line")
        print("Usage:")
        print("  echo '{\"session_id\":\"...\"}' | ccsl")
        print("  echo '{\"session_id\":\"...\"}' | ccsl --show 1,2")
        print("  echo '{\"session_id\":\"...\"}' | ccsl --show simple")
        print("  echo '{\"session_id\":\"...\"}' | ccsl --show all")
        print()
        print("Options:")
        print("  --show 1,2,3,4    Show specific lines (comma-separated)")
        print("  --show simple     Show compact and session lines (2,3)")
        print("  --show all        Show all lines")
        print("  --schedule        Show next calendar event (swaps with Line 1)")
        print("  --setup           Configure Claude Code settings.json")
        print("  --update          Check for updates now")
        print("  --rollback        Rollback to previous version")
        print("  --version         Show version")
        print("  --help            Show this help")
        return

    # Handle setup (early exit, no stdin needed)
    if args.setup:
        if not do_setup():
            raise SystemExit(1)
        return

    # Handle auto-update commands (early exit, no stdin needed)
    if args.self_update:
        do_self_update()
        return
    if args.update:
        do_update_foreground()
        return
    if args.rollback:
        do_rollback()
        return

    # Override display settings based on --show argument
    global SHOW_LINE1, SHOW_LINE2, SHOW_LINE3, SHOW_LINE4
    if args.show:
        # Reset all to False first
        SHOW_LINE1 = SHOW_LINE2 = SHOW_LINE3 = SHOW_LINE4 = False
        
        if args.show.lower() == 'all':
            SHOW_LINE1 = SHOW_LINE2 = SHOW_LINE3 = SHOW_LINE4 = True
        elif args.show.lower() == 'simple':
            SHOW_LINE2 = SHOW_LINE3 = True  # Show lines 2,3 (compact and session)
        else:
            # Parse comma-separated line numbers
            try:
                lines = [int(x.strip()) for x in args.show.split(',')]
                if 1 in lines: SHOW_LINE1 = True
                if 2 in lines: SHOW_LINE2 = True
                if 3 in lines: SHOW_LINE3 = True
                if 4 in lines: SHOW_LINE4 = True
            except ValueError:
                print("Error: Invalid --show format. Use: 1,2,3,4, simple, or all", file=sys.stderr)
                return

    # Agent name: resolved after JSON parse (API field > env var)
    agent_name = None

    try:
        # Read JSON from stdin
        input_data = sys.stdin.read()
        if not input_data.strip():
            # No input provided - just exit silently
            return
        data = json.loads(input_data)
        _forward_to_ccstatusbar(input_data)

        _diagnose_stdin(data)
        _watch_schema_drift(data)
        maybe_keep_warm(data)

        # Optional stdin dump for debugging.
        # Opt-in via env var STATUSLINE_DUMP_STDIN=<path>, OR by touching ~/.claude/.statusline-dump-stdin
        # (flag file path is used as dump destination when env not set).
        _dump_flag = Path.home() / '.claude' / '.statusline-dump-stdin'
        _dump_dest = os.environ.get('STATUSLINE_DUMP_STDIN') or (str(_dump_flag) + '.log' if _dump_flag.exists() else None)
        if _dump_dest:
            try:
                with open(Path(_dump_dest).expanduser(), 'a') as _f:
                    _f.write(f"\n--- {datetime.now().isoformat()} ---\n{input_data.rstrip()}\n")
            except Exception:
                pass

        # ========================================
        # API DATA EXTRACTION (Claude Code stdin)
        # ========================================
        api_cost = data.get('cost', {})
        api_context = data.get('context_window', {})
        api_rate_limits = data.get('rate_limits', {})

        # API provided values (use these instead of manual calculation where possible)
        api_total_cost = api_cost.get('total_cost_usd', 0)
        api_input_tokens = api_context.get('total_input_tokens', 0)
        api_context_size = api_context.get('context_window_size', 200000)

        # Lines changed (v2.1.6+ feature)
        api_lines_added = api_cost.get('total_lines_added', 0)
        api_lines_removed = api_cost.get('total_lines_removed', 0)

        # Session duration from API (fallback when block_stats unavailable)
        api_total_duration_ms = api_cost.get('total_duration_ms')

        # 200K token exceeded flag

        # Current usage cache details (fallback for cache ratio)
        api_current_usage = api_context.get('current_usage') or {}
        api_current_cache_creation = api_current_usage.get('cache_creation_input_tokens', 0)
        api_current_cache_read = api_current_usage.get('cache_read_input_tokens', 0)

        # Context window percentage (v2.1.6+ feature)
        # These are pre-calculated by Claude Code and more accurate than manual calculation
        api_used_percentage = api_context.get('used_percentage')  # v2.1.6+

        # Dynamic compaction threshold (80% of context window)
        compaction_threshold = api_context_size * 0.8

        # Extract basic values
        model = data.get('model', {}).get('display_name', 'Unknown')
        model_id = data.get('model', {}).get('id', '')

        workspace = data.get('workspace', {})
        current_dir = os.path.basename(workspace.get('current_dir', data.get('cwd', '.')))
        session_id = data.get('session_id') or data.get('sessionId')

        # Agent name: API field > env var > None
        if not args.show:
            agent_name = data.get('agent', {}).get('name') or os.environ.get('CLAUDE_CODE_AGENT_NAME')
        
        # Get git info
        git_branch, modified_files, untracked_files = get_git_info(
            workspace.get('current_dir', data.get('cwd', '.'))
        )
        
        # Get token usage
        total_tokens = 0
        error_count = 0
        user_messages = 0
        assistant_messages = 0
        input_tokens = 0
        output_tokens = 0
        cache_creation = 0
        cache_read = 0
        

        # Build ratelimit_data from stdin rate_limits (CC v2.1.80+)
        ratelimit_data = None
        api_block_start_utc = None
        if api_rate_limits and (SHOW_LINE4 or SHOW_LINE3):
            def _to_iso(val):
                """Convert resets_at to ISO 8601 string (handles Unix timestamp or ISO string)."""
                if val is None:
                    return None
                if isinstance(val, (int, float)):
                    return datetime.fromtimestamp(val, tz=timezone.utc).isoformat()
                return str(val)

            ratelimit_data = {}
            fh = api_rate_limits.get('five_hour')
            if fh:
                ratelimit_data['five_hour'] = {
                    'utilization': fh.get('used_percentage'),
                    'resets_at': _to_iso(fh.get('resets_at')),
                }
            sd = api_rate_limits.get('seven_day')
            if sd:
                ratelimit_data['seven_day'] = {
                    'utilization': sd.get('used_percentage'),
                    'resets_at': _to_iso(sd.get('resets_at')),
                }
            extra = api_rate_limits.get('extra_usage')
            if isinstance(extra, dict):
                ratelimit_data['extra_usage'] = extra
            if not ratelimit_data:
                ratelimit_data = None
            # Compute api_block_start_utc from five_hour resets_at
            if ratelimit_data and (ratelimit_data.get('five_hour') or {}).get('resets_at'):
                try:
                    resets_at = datetime.fromisoformat(ratelimit_data['five_hour']['resets_at'])
                    api_start = resets_at - timedelta(hours=5)
                    api_block_start_utc = api_start.astimezone(timezone.utc).replace(tzinfo=None)
                except (ValueError, TypeError):
                    pass

        # 5時間ブロック検出システム (cached: 30s TTL)
        block_stats = None
        current_block = None  # 初期化して変数スコープ問題を回避
        if session_id:
            try:
                block_stats, current_block = _get_cached_block_data(session_id, api_block_start_utc)

                # 統計データを設定 - Compact用は現在セッションのみ
                # Compact line用: 現在セッションのトークンのみ（block_statsの有無に関わらず計算）
                # transcript_pathが提供されていればそれを使用、なければsession_idから探す
                transcript_path_str = data.get('transcript_path')
                if transcript_path_str:
                    transcript_file = Path(transcript_path_str)
                else:
                    transcript_file = find_session_transcript(session_id)

                if transcript_file and transcript_file.exists():
                    try:
                        (total_tokens, _, error_count, user_messages, assistant_messages,
                         input_tokens, output_tokens, cache_creation, cache_read) = calculate_tokens_from_transcript(transcript_file)
                    except Exception as e:
                        # Log error for debugging Compact freeze issue
                        with open(Path.home() / '.claude' / 'statusline-error.log', 'a') as f:
                            f.write(f"\n{datetime.now()}: Error calculating Compact tokens: {e}\n")
                            f.write(f"Transcript file: {transcript_file}\n")
                        # Use block_stats as fallback if available
                        if block_stats:
                            total_tokens = 0
                            user_messages = block_stats.get('user_messages', 0)
                            assistant_messages = block_stats.get('assistant_messages', 0)
                            error_count = block_stats.get('error_count', 0)
                        else:
                            total_tokens = 0
                else:
                    # フォールバック: block_statsがあればそれを使用
                    if block_stats:
                        total_tokens = 0
                        user_messages = block_stats.get('user_messages', 0)
                        assistant_messages = block_stats.get('assistant_messages', 0)
                        error_count = block_stats.get('error_count', 0)
                        input_tokens = 0
                        output_tokens = 0
                        cache_creation = 0
                        cache_read = 0
            except Exception:

                # フォールバック: 従来の単一ファイル方式
                # transcript_pathが提供されていればそれを使用、なければsession_idから探す
                transcript_path_str = data.get('transcript_path')
                if transcript_path_str:
                    transcript_file = Path(transcript_path_str)
                else:
                    transcript_file = find_session_transcript(session_id)

                if transcript_file and transcript_file.exists():
                    (total_tokens, _, error_count, user_messages, assistant_messages,
                     input_tokens, output_tokens, cache_creation, cache_read) = calculate_tokens_from_transcript(transcript_file)
        
        # Current context is input-only: fresh input + cache writes + cache
        # reads. Prefer the per-component snapshot over totals, which older
        # Claude Code versions could report cumulatively. A null snapshot is
        # authoritative at startup / after compaction; don't revive old usage.
        context_cache_read = 0
        if 'current_usage' in api_context:
            compact_tokens = (
                api_current_usage.get('input_tokens', 0)
                + api_current_cache_creation + api_current_cache_read
            )
            context_cache_read = api_current_cache_read
        elif 'total_input_tokens' in api_context:
            compact_tokens = api_input_tokens
        else:
            # Legacy payloads: the transcript parser keeps the latest response,
            # not a cumulative total. Output is excluded here as in the API.
            compact_tokens = input_tokens + cache_creation + cache_read
            context_cache_read = cache_read

        if api_used_percentage is not None:
            percentage = min(100, round(api_used_percentage))
            percentage_of_full_context = True
        else:
            percentage = min(100, round((compact_tokens / api_context_size) * 100))
            percentage_of_full_context = False

        # Get additional info
        active_files = len(workspace.get('active_files', []))
        task_status = data.get('task', {}).get('status', 'idle')
        current_time = get_time_info()
        # 5時間ブロック時間計算
        duration_seconds = None
        session_duration = None
        if block_stats:
            # ブロック統計から時間情報を取得
            duration_seconds = block_stats['duration_seconds']
        elif api_total_duration_ms is not None:
            # Fallback: API-provided total session duration
            duration_seconds = api_total_duration_ms / 1000.0

        if duration_seconds is not None:
            if duration_seconds < 60:
                session_duration = f"{int(duration_seconds)}s"
            elif duration_seconds < 3600:
                session_duration = f"{int(duration_seconds/60)}m"
            else:
                hours = int(duration_seconds/3600)
                minutes = int((duration_seconds % 3600) / 60)
                session_duration = f"{hours}h{minutes}m" if minutes > 0 else f"{hours}h"
        
        # Calculate cost - prefer API value, fallback to manual calculation
        if api_total_cost > 0:
            session_cost = api_total_cost
        else:
            request_prompt_tokens = _request_prompt_tokens(api_current_usage)
            if _is_haiku_55(model, model_id) and request_prompt_tokens is not None:
                # Claude Code's current_usage is a single context snapshot;
                # use all of its input components to choose Haiku's price.
                _, c5, c1, cr = extract_cache_breakdown(api_current_usage)
                session_cost = calculate_cost(
                    api_current_usage.get('input_tokens', 0),
                    api_current_usage.get('output_tokens', 0) or 0,
                    0, cr, model, model_id,
                    cache_creation_5m=c5, cache_creation_1h=c1,
                    prompt_tokens=request_prompt_tokens,
                )
            else:
                # Legacy transcript totals do not establish the per-request
                # prompt length. Haiku 5.5 therefore uses its conservative tier.
                session_cost = calculate_cost(input_tokens, output_tokens, cache_creation, cache_read, model, model_id)

        # 従量モデル (Fable 等): 直前ターンの従量分だけを transcript から積算。
        # transcript が読めなければ非表示 (累計値で誤解させるより隠す)
        # fast mode のターンも usage credits 払い (Opus でも)
        metered = is_metered_model(model, model_id) or data.get('fast_mode') is True
        metered_cost = 0
        if metered:
            metered_cost = calculate_metered_cost_from_transcript(data.get('transcript_path')) or 0
        
        # ========================================
        # RESPONSIVE DISPLAY MODE SYSTEM
        # ========================================

        # Get terminal size (1 call, width and height together)
        terminal_width, terminal_height = get_terminal_size()
        display_mode = get_display_mode(terminal_width)

        # 環境変数で強制モード指定（テスト/デバッグ用）
        forced_mode = os.environ.get('STATUSLINE_DISPLAY_MODE')
        if forced_mode in ('full', 'compact', 'tight'):
            display_mode = forced_mode

        # 従来の環境変数（後方互換性）
        output_mode = os.environ.get('STATUSLINE_MODE', 'multi')
        if output_mode == 'single':
            display_mode = 'tight'

        # Calculate common values
        total_messages = user_messages + assistant_messages

        # Cache reads already belong to compact_tokens. Adding them again
        # halves a nearly fully cached prompt's ratio and hides its badge.
        cache_ratio = (context_cache_read / compact_tokens * 100) if compact_tokens > 0 else 0

        # Calculate block progress
        block_progress = 0
        if duration_seconds is not None:
            hours_elapsed = duration_seconds / 3600
            block_progress = (hours_elapsed % 5) / 5 * 100

        # Generate session time info
        # (legacy fallback display: block_stats start is hour-floored when no
        # rate_limits — the exact-minute range comes from get_api_session_time_range)
        session_time_info = ""
        if block_stats and duration_seconds is not None:
            try:
                start_time_utc = block_stats['start_time']
                start_time_local = convert_utc_to_local(start_time_utc)
                session_start_time = start_time_local.strftime("%H:%M")
                end_time_local = start_time_local + timedelta(hours=5)
                session_end_time = end_time_local.strftime("%H:%M")

                now_local = datetime.now()
                if now_local > end_time_local:
                    session_time_info = f"{Colors.BRIGHT_YELLOW}{current_time}{Colors.RESET} {Colors.BRIGHT_YELLOW}(ended at {session_end_time}){Colors.RESET}"
                else:
                    session_time_info = f"{Colors.BRIGHT_WHITE}{current_time}{Colors.RESET} {Colors.BRIGHT_GREEN}({session_start_time} to {session_end_time}){Colors.RESET}"
            except Exception:
                session_time_info = f"{Colors.BRIGHT_WHITE}{current_time}{Colors.RESET}"

        # ratelimit_data and api_block_start_utc already fetched above (before block data)
        # Compute downstream values that depend on ratelimit_data
        api_session_range = None
        weekly_line = None
        weekly_timeline = None
        weekly_metered_cost = 0
        try:
            api_session_range = get_api_session_time_range(ratelimit_data) if ratelimit_data else None
            if SHOW_LINE4 and ratelimit_data:
                weekly_timeline, weekly_metered_cost = generate_weekly_timeline(ratelimit_data)
                weekly_line = get_weekly_line(ratelimit_data, weekly_timeline,
                                              metered_cost=weekly_metered_cost if metered else None)
        except Exception as e:
            print(f"[ccsl] weekly generation error: {e}", file=sys.stderr)

        # Compute burn_current_pos from five_hour.resets_at (same pattern as Weekly)
        burn_current_pos = None
        if ratelimit_data:
            five_hour = ratelimit_data.get('five_hour')
            if five_hour and five_hour.get('resets_at'):
                try:
                    resets_at = datetime.fromisoformat(five_hour['resets_at'])
                    now = datetime.now(timezone.utc)
                    block_start = resets_at - timedelta(hours=5)
                    elapsed = (now - block_start).total_seconds()
                    total = 5 * 3600
                    burn_current_pos = max(0.0, min(1.0, elapsed / total))
                except (ValueError, TypeError):
                    pass

        # Compute weekly_current_pos from seven_day.resets_at
        weekly_current_pos = None
        if ratelimit_data:
            seven_day = ratelimit_data.get('seven_day')
            if seven_day and seven_day.get('resets_at'):
                try:
                    resets_at = datetime.fromisoformat(seven_day['resets_at'])
                    now = datetime.now(timezone.utc)
                    week_start = resets_at - timedelta(days=7)
                    elapsed = (now - week_start).total_seconds()
                    total = 7 * 86400
                    weekly_current_pos = max(0.0, min(1.0, elapsed / total))
                except (ValueError, TypeError):
                    pass

        # Generate burn line and timeline for context
        # burn_timeline is needed by Line 3 (Session sparkline)
        burn_line = ""
        burn_timeline = []
        block_tokens = 0
        if (SHOW_LINE3 or SHOW_LINE4) and block_stats:
            session_data = {
                'total_tokens': block_stats['total_tokens'],
                'duration_seconds': duration_seconds if duration_seconds and duration_seconds > 0 else 1,
                'start_time': block_stats.get('start_time'),
                'efficiency_ratio': block_stats.get('efficiency_ratio', 0),
                'current_cost': session_cost
            }
            burn_line = get_burn_line(session_data, session_id, block_stats, current_block, burn_current_pos)
            burn_timeline = generate_real_burn_timeline(block_stats, current_block, api_block_start_utc)
            block_tokens = block_stats.get('total_tokens', 0)

        # 従量モデル使用中: この 5h ブロックの従量分コスト (Session 行末尾用)
        block_metered_cost = 0
        if metered and current_block and current_block.get('messages'):
            block_metered_cost = _metered_cost_from_messages(current_block['messages'])

        # Build context dictionary for formatters
        # Schedule idle guard: suppress calendar when assistant has stopped
        show_schedule = SHOW_SCHEDULE or args.schedule
        if show_schedule:
            try:
                sf = Path.home() / '.claude' / '.schedule_swap_state'
                if sf.exists() and sf.read_text().strip() == 'idle':
                    show_schedule = False
            except (IOError, OSError):
                pass

        ctx = {
            'model': model,
            'git_branch': git_branch,
            'modified_files': modified_files,
            'untracked_files': untracked_files,
            'current_dir': current_dir,
            'active_files': active_files,
            'total_messages': total_messages,
            'lines_added': api_lines_added,
            'lines_removed': api_lines_removed,
            'error_count': error_count,
            'task_status': task_status,
            'session_cost': session_cost,
            'metered': metered,
            'metered_cost': metered_cost,
            'extra_usage': (api_rate_limits or {}).get('extra_usage') if isinstance(api_rate_limits, dict) else None,
            'compact_tokens': compact_tokens,
            'compaction_threshold': compaction_threshold,
            'percentage': percentage,
            'cache_ratio': cache_ratio,
            'session_duration': session_duration,
            'block_progress': block_progress,
            'session_time_info': session_time_info,
            'burn_line': burn_line,
            'burn_timeline': burn_timeline,
            'burn_current_pos': burn_current_pos,
            'block_tokens': block_tokens,
            'block_metered_cost': block_metered_cost,
            'weekly_metered_cost': weekly_metered_cost,
            'weekly_line': weekly_line,
            'weekly_timeline': weekly_timeline if SHOW_LINE4 else None,
            'weekly_current_pos': weekly_current_pos,
            'ratelimit_data': ratelimit_data,
            'api_session_range': api_session_range,
            'five_hour_utilization': (ratelimit_data.get('five_hour') or {}).get('utilization') if ratelimit_data else None,
            'session_duration_seconds': duration_seconds,
            'show_line1': SHOW_LINE1,
            'show_line2': SHOW_LINE2,
            'show_line3': SHOW_LINE3,
            'show_line4': SHOW_LINE4,
            'show_schedule': show_schedule,
            'context_size': api_context_size,
            'reported_context_size': api_context.get('context_window_size'),
            'percentage_of_full_context': percentage_of_full_context,
            'model_id': model_id,
            'effort': (data.get('effort') or {}).get('level') if isinstance(data.get('effort'), dict) else None,
            'fast_mode': data.get('fast_mode') is True,
            'pr': data.get('pr'),
            'prompt_cache': data.get('prompt_cache'),
        }

        # Select formatter based on display mode and terminal height (with hysteresis)
        height_mode = get_height_mode(terminal_height)

        if agent_name:
            lines = [format_agent_line(ctx, agent_name)]
        elif not args.show and height_mode == 'minimal':
            # Short terminal: 1-line minimal mode
            lines = format_output_minimal(ctx, terminal_width)
        elif display_mode == 'full':
            lines = format_output_full(ctx, terminal_width)
        elif display_mode == 'compact':
            lines = format_output_compact(ctx)
        else:  # tight
            lines = format_output_tight(ctx)

        # Prepend dead agent warning if any
        dead_agents = get_dead_agents()
        if dead_agents and not agent_name:  # Don't show on agent panes themselves
            dead_names = ", ".join(dead_agents)
            warning = f"{Colors.BRIGHT_RED}\u26a0\ufe0f DEAD: {dead_names}{Colors.RESET}"
            lines.insert(0, warning)

        if is_retired_package_install():
            lines.append(f"{Colors.BRIGHT_YELLOW}ccsl: pip/brew retired, no updates. Reinstall: github.com/usedhonda/statusline{Colors.RESET}")

        # Output lines (flush=True to avoid partial reads when piped to Claude Code)
        output = "\n".join(f"\033[0m\033[1;97m{line}\033[0m" for line in lines)
        sys.stdout.write(output + "\n")
        sys.stdout.flush()

        # Background auto-update check (fire-and-forget, never breaks statusline)
        try:
            maybe_check_update()
        except Exception:
            pass

    except Exception as e:
        # Fallback status line on error
        sys.stdout.write(f"{Colors.BRIGHT_RED}[Error]{Colors.RESET} . | 0 | 0%\n")
        sys.stdout.write(f"{Colors.LIGHT_GRAY}Check ~/.claude/statusline-error.log{Colors.RESET}\n")
        sys.stdout.flush()
        
        # Error diagnostics are not an opt-in stdin dump. Future/unknown input
        # fields and exception messages can contain private values, so record
        # only the exception type and stack locations (no locals or messages).
        # Full input remains available through STATUSLINE_DUMP_STDIN above.
        try:
            import traceback
            log_file = Path.home() / '.claude' / 'statusline-error.log'
            fd = os.open(log_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(f"{datetime.now()}: {type(e).__name__}\n")
                for frame in traceback.extract_tb(e.__traceback__):
                    f.write(f"  {Path(frame.filename).name}:{frame.lineno} in {frame.name}\n")
                f.write("Input values omitted; use STATUSLINE_DUMP_STDIN for an explicit diagnostic dump.\n\n")
        except OSError:
            pass  # Logging failure must not break the fallback already printed.

def calculate_tokens_since_time(start_time, session_id):
    """📊 SESSION LINE SYSTEM: Calculate tokens for current session only
    
    Calculates tokens from session start time to now for the burn line display.
    This is SESSION scope, NOT block scope. Used for burn rate calculations.
    
    CRITICAL: This is for the Burn line, NOT the Compact line.
    
    Args:
        start_time: Session start time (from Session line display)
        session_id: Current session ID
    Returns:
        int: Session tokens for burn rate calculation
    """
    try:
        if not start_time or not session_id:
            return 0
        
        transcript_file = find_session_transcript(session_id)
        if not transcript_file:
            return 0
        
        # Normalize start_time to UTC for comparison
        start_time_utc = convert_local_to_utc(start_time)
        
        session_messages = []
        processed_hashes = set()  # For duplicate removal 
        
        with open(transcript_file, 'r') as f:
            for line in f:
                try:
                    data = json.loads(line.strip())
                    if not data:
                        continue
                    
                    # Remove duplicates: messageId + requestId
                    message_id = data.get('message', {}).get('id')
                    request_id = data.get('requestId')
                    if message_id and request_id:
                        unique_hash = f"{message_id}:{request_id}"
                        if unique_hash in processed_hashes:
                            continue  # Skip duplicate
                        processed_hashes.add(unique_hash)
                    
                    # Get message timestamp
                    msg_timestamp = data.get('timestamp')
                    if not msg_timestamp:
                        continue
                    
                    # Parse timestamp and normalize to UTC
                    if isinstance(msg_timestamp, str):
                        msg_time = datetime.fromisoformat(msg_timestamp.replace('Z', '+00:00'))
                        if msg_time.tzinfo is None:
                            msg_time = msg_time.replace(tzinfo=timezone.utc)
                        msg_time_utc = msg_time.astimezone(timezone.utc)
                    else:
                        continue
                    
                    # Only include messages from session start time onwards
                    if msg_time_utc >= start_time_utc:
                        # Check for any messages with usage data (not just assistant)
                        if data.get('message', {}).get('usage'):
                            session_messages.append(data)
                
                except (json.JSONDecodeError, ValueError, TypeError):
                    continue
        
        # Sum all usage from session messages (each message is individual usage)
        total_input_tokens = 0
        total_output_tokens = 0
        total_cache_creation = 0
        total_cache_read = 0
        
        for message in session_messages:
            usage = message.get('message', {}).get('usage', {})
            if usage:
                total_input_tokens += usage.get('input_tokens', 0)
                total_output_tokens += usage.get('output_tokens', 0)
                total_cache_creation += usage.get('cache_creation_input_tokens', 0)
                total_cache_read += usage.get('cache_read_input_tokens', 0)
        
        #  nonCacheTokens for display (like burn rate indicator)
        non_cache_tokens = total_input_tokens + total_output_tokens
        cache_tokens = total_cache_creation + total_cache_read
        total_with_cache = non_cache_tokens + cache_tokens
        
        # Return cache-included tokens (like )
        return total_with_cache  #  cache tokens in display
        
    except Exception:
        return 0

# REMOVED: calculate_true_session_cumulative() - unused function (replaced by calculate_tokens_since_time)

# REMOVED: get_session_cumulative_usage() - unused function (5th line display not implemented)

# ============================================
# Block stats / transcript cache management
# ============================================

def _get_block_stats_cache_file(api_block_start_utc=None):
    """Block stats cache path, one per 5-hour window.

    Sessions don't all see the same window: one that hasn't received
    rate_limits yet has none. Sharing one file made them evict each other's
    cache on every run and keep a rebuild running nonstop.
    """
    key = _serialize_datetime(api_block_start_utc) if api_block_start_utc else 'local'
    key = re.sub(r'[^0-9A-Za-z]', '', key)
    return Path.home() / '.claude' / f'.block_stats_cache.{key}.json'

def _get_transcript_stats_cache_file(file_path):
    """Per-transcript stats cache, so concurrent sessions don't evict each other."""
    key = hashlib.sha1(str(file_path).encode('utf-8')).hexdigest()[:16]
    return Path.home() / '.claude' / '.transcript_stats' / f'{key}.json'

def _serialize_datetime(dt):
    """Convert datetime to ISO string for JSON cache serialization."""
    if dt is None:
        return None
    if hasattr(dt, 'isoformat'):
        return dt.isoformat()
    return str(dt)

def _deserialize_datetime(s):
    """Convert ISO string back to datetime object."""
    if s is None:
        return None
    if isinstance(s, str):
        return datetime.fromisoformat(s)
    return s

def _get_transcript_fingerprint(hours_limit=6):
    """Get per-file fingerprint of transcript files (stat() only, no parsing).

    Returns: (fingerprint_dict, file_list)
      fingerprint_dict: {str(path): [mtime_ns, size], ...}
      file_list: [Path, ...] for reuse by load_all_messages_chronologically
    """
    files = find_all_transcript_files(hours_limit=hours_limit)
    if not files:
        return {}, []
    fp = {}
    for f in files:
        try:
            st = f.stat()
            fp[str(f)] = [st.st_mtime_ns, st.st_size]
        except OSError:
            continue
    return fp, files

def _run_detached(lock, work):
    """Run work() in a detached child so the statusline can return at once.

    One child per lock at a time; a lock older than REFRESH_LOCK_MAX is abandoned.
    """
    try:
        if time.time() - lock.stat().st_mtime > REFRESH_LOCK_MAX:
            lock.unlink()
    except OSError:
        pass
    try:
        os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except OSError:
        return
    try:
        pid = os.fork()
    except (OSError, AttributeError):
        _release_lock(lock)
        return
    if pid:
        return
    # Child: detach from Claude Code's pipes so it doesn't wait on us.
    try:
        os.setsid()
        devnull = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(devnull, fd)
        work()
    except Exception:
        pass
    finally:
        _release_lock(lock)
        os._exit(0)


def _release_lock(lock):
    try:
        lock.unlink()
    except OSError:
        pass


def _refresh_block_cache_in_background(session_id, api_block_start_utc):
    _run_detached(_get_block_stats_cache_file(api_block_start_utc).with_suffix('.lock'),
                  lambda: _get_cached_block_data(session_id, api_block_start_utc, force_refresh=True))


def _get_cached_block_data(session_id, api_block_start_utc=None, force_refresh=False):
    """Get block_stats and current_block from 30s file cache or by computing.

    On cache hit:  returns (block_stats, current_block) from disk (<1ms).
    On cache miss: runs full JSONL scan, saves result, returns data.
    When api_block_start_utc is provided, uses API-derived 5-hour window
    instead of local floor_to_hour() detection for accurate message coverage.
    Returns (None, None) on error.
    """
    # --- transcript fingerprint (stat() only, <1ms) ---
    transcript_fp, transcript_files = _get_transcript_fingerprint()

    # --- cache hit path ---
    cache_file = _get_block_stats_cache_file(api_block_start_utc)
    current_api_start_str = _serialize_datetime(api_block_start_utc) if api_block_start_utc else None
    try:
        if cache_file.exists() and not force_refresh:
            with open(cache_file, 'r') as f:
                cached = json.load(f)
            cached_api_start = cached.get('api_block_start_utc')
            cached_fp = cached.get('transcript_fingerprint')
            age = time.time() - cached.get('timestamp', 0)
            fresh = (cached_fp == transcript_fp and age < BLOCK_STATS_CACHE_TTL)
            # With several live sessions the fingerprint changes on nearly every
            # run, and a full rescan takes seconds — longer than Claude Code waits.
            # Serve the slightly stale result and rebuild it in a detached child.
            usable = (cached_fp is not None and cached_api_start == current_api_start_str
                      and (fresh or age < BLOCK_STATS_STALE_MAX))
            if usable:
                if not fresh and age >= BLOCK_STATS_REFRESH_INTERVAL:
                    _refresh_block_cache_in_background(session_id, api_block_start_utc)
                # Deserialize block_stats
                bs = cached.get('block_stats')
                if bs:
                    bs['start_time'] = _deserialize_datetime(bs.get('start_time'))
                # Deserialize current_block
                cb = cached.get('current_block')
                if cb:
                    cb['start_time'] = _deserialize_datetime(cb.get('start_time'))
                    cb['end_time'] = _deserialize_datetime(cb.get('end_time'))
                    cb['actual_end_time'] = _deserialize_datetime(cb.get('actual_end_time'))
                    for msg in cb.get('messages', []):
                        msg['timestamp'] = _deserialize_datetime(msg.get('timestamp'))
                return bs, cb
    except (json.JSONDecodeError, OSError):
        pass

    # --- cache miss path ---
    # A foreground rescan outlasts Claude Code's wait and gets killed before it
    # writes the cache, so build it in the background and show no block yet.
    if not force_refresh:
        _refresh_block_cache_in_background(session_id, api_block_start_utc)
        return None, None

    block_stats = None
    current_block = None
    try:
        all_messages = load_all_messages_chronologically(transcript_files=transcript_files)

        if api_block_start_utc is not None:
            # Use API-derived window for precise message filtering (bypasses floor_to_hour drift)
            api_block_end_utc = api_block_start_utc + timedelta(hours=5)
            window_messages = []
            for msg in all_messages:
                msg_time = msg['timestamp']
                if hasattr(msg_time, 'tzinfo') and msg_time.tzinfo:
                    msg_time = msg_time.astimezone(timezone.utc).replace(tzinfo=None)
                if api_block_start_utc <= msg_time < api_block_end_utc:
                    window_messages.append(msg)

            if window_messages:
                now = datetime.now(timezone.utc).replace(tzinfo=None)
                current_block = create_session_block(
                    api_block_start_utc, window_messages, now,
                    5 * 60 * 60 * 1000
                )
                try:
                    block_stats = calculate_block_statistics_with_deduplication(current_block, session_id)
                except Exception:
                    block_stats = None
        else:
            # Fallback: local block detection when API data is unavailable
            try:
                blocks = detect_five_hour_blocks(all_messages)
            except Exception:
                blocks = []
            current_block = find_current_session_block(blocks, session_id)
            if current_block:
                try:
                    block_stats = calculate_block_statistics_with_deduplication(current_block, session_id)
                except Exception:
                    block_stats = None
            elif blocks:
                active_blocks = [b for b in blocks if b.get('is_active', False)]
                if active_blocks:
                    current_block = active_blocks[-1]
                    try:
                        block_stats = calculate_block_statistics_with_deduplication(current_block, session_id)
                    except Exception:
                        block_stats = None
    except Exception:
        return None, None

    # --- write cache ---
    if block_stats is not None or current_block is not None:
        try:
            cache_data = {
                'timestamp': time.time(),
                'api_block_start_utc': current_api_start_str,
                'transcript_fingerprint': transcript_fp,
            }
            if block_stats:
                bs_copy = dict(block_stats)
                bs_copy['start_time'] = _serialize_datetime(bs_copy.get('start_time'))
                cache_data['block_stats'] = bs_copy
            if current_block:
                cb_ser = {
                    'start_time': _serialize_datetime(current_block.get('start_time')),
                    'end_time': _serialize_datetime(current_block.get('end_time')),
                    'actual_end_time': _serialize_datetime(current_block.get('actual_end_time')),
                    'duration_seconds': current_block.get('duration_seconds'),
                    'is_active': current_block.get('is_active'),
                    'messages': [],
                }
                for msg in current_block.get('messages', []):
                    cb_ser['messages'].append({
                        'timestamp': _serialize_datetime(msg.get('timestamp')),
                        'session_id': msg.get('session_id'),
                        'type': msg.get('type'),
                        'usage': msg.get('usage'),
                        'model': msg.get('model'),
                        'uuid': msg.get('uuid'),
                        'message_id': msg.get('message_id'),
                        'requestId': msg.get('requestId'),
                    })
                cache_data['current_block'] = cb_ser
            tmp = cache_file.with_suffix('.tmp')
            with open(tmp, 'w') as f:
                json.dump(cache_data, f)
            tmp.rename(cache_file)
        except (OSError, TypeError):
            pass

    return block_stats, current_block

def _save_transcript_stats_cache(cache_file, file_path, inode, state):
    """Write one transcript's stats cache atomically."""
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_file.with_suffix(f'.{os.getpid()}.tmp')
        tmp.write_text(json.dumps(dict(state, file_path=str(file_path), inode=inode)))
        tmp.rename(cache_file)
    except OSError:
        pass


# ============================================
# Auto-update mechanism
# ============================================

def get_update_cache_file():
    """Get auto-update cache file path (lazy initialization)."""
    global AUTO_UPDATE_CACHE_FILE
    if AUTO_UPDATE_CACHE_FILE is None:
        AUTO_UPDATE_CACHE_FILE = Path.home() / '.claude' / '.statusline_update.json'
    return AUTO_UPDATE_CACHE_FILE

def get_update_lock_file():
    """Get auto-update lock file path (lazy initialization)."""
    global AUTO_UPDATE_LOCK_FILE
    if AUTO_UPDATE_LOCK_FILE is None:
        AUTO_UPDATE_LOCK_FILE = Path.home() / '.claude' / '.statusline_update.lock'
    return AUTO_UPDATE_LOCK_FILE

def load_update_cache():
    """Load update metadata; malformed cache files are treated as absent."""
    try:
        with open(get_update_cache_file(), encoding='utf-8') as f:
            cache = json.load(f)
        if not isinstance(cache, dict):
            return None
        import math
        checked_at = cache.get('last_check', 0)
        if isinstance(checked_at, bool) or not isinstance(checked_at, (int, float)) or not math.isfinite(checked_at):
            return None
        if any(key in cache and not isinstance(cache[key], str) for key in ('etag', 'content_hash')):
            return None
        return cache
    except (ValueError, OSError, OverflowError):
        return None


def _save_update_cache(data):
    """Atomically save metadata without leaving temporary files on failure."""
    import tempfile
    temporary = None
    try:
        cache_file = get_update_cache_file()
        fd, temporary = tempfile.mkstemp(dir=str(cache_file.parent), suffix='.json.tmp')
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f)
        os.replace(temporary, cache_file)
    except OSError:
        pass
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def _acquire_update_lock():
    """Return an exclusively locked descriptor, or None if unavailable.

    Keep one inode: deleting a lock file lets two processes lock different
    files at the same path. The OS releases this lock even if an updater dies.
    """
    import stat
    fd = None
    try:
        lock_file = get_update_lock_file()
        if lock_file.is_symlink():
            return None
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError('update lock is not a private regular file')
        if os.name == 'nt':
            import msvcrt
            if info.st_size == 0:
                os.write(fd, b'\0')
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except (OSError, ImportError):
        if fd is not None:
            os.close(fd)
        return None


def _release_update_lock(fd):
    """Closing the owner descriptor releases the lock; never unlink it."""
    if fd is not None:
        os.close(fd)


def _is_update_disabled():
    """Check update policy and protect source/package/development installs."""
    if os.environ.get('STATUSLINE_AUTO_UPDATE', '1') == '0':
        return True
    if (Path.home() / '.claude' / '.statusline_no_update').exists():
        return True
    target = Path.home() / '.claude' / 'statusline.py'
    if target.is_symlink():
        return True
    return Path(__file__).resolve() != target.resolve()


def is_retired_package_install(script_path=None):
    """pip/brew builds are frozen at their last release and never self-update."""
    parts = Path(script_path or __file__).resolve().parts
    return 'site-packages' in parts or 'Cellar' in parts


def maybe_check_update():
    """Spawn a background check when due; the child owns the update lock."""
    if _is_update_disabled():
        return
    cache = load_update_cache() or {}
    if time.time() - cache.get('last_check', 0) < AUTO_UPDATE_CHECK_TTL:
        return
    # Avoid spawning while a check is running. Simultaneous callers may both
    # launch, so each child also locks and rechecks freshness before any HTTP.
    lock = _acquire_update_lock()
    if lock is None:
        return
    _release_update_lock(lock)
    try:
        subprocess.Popen(
            [sys.executable, str(Path.home() / '.claude' / 'statusline.py'), '--self-update'],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


def _atomic_write_update_file(path, content):
    """Install or back up bytes without following an existing destination link."""
    import tempfile
    fd, temporary = tempfile.mkstemp(dir=str(path.parent), suffix='.py.tmp')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(content)
        os.chmod(temporary, 0o755)
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _run_update(foreground=False):
    """One guarded, serialized download/validation/install path for both modes."""
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    def report(message):
        if foreground:
            print(message)
        else:
            try:
                with open(Path.home() / '.claude' / 'statusline-update.log', 'a', encoding='utf-8') as f:
                    f.write(f'{datetime.now().isoformat()}: {message}\n')
            except OSError:
                pass

    if _is_update_disabled():
        if foreground:
            print('Auto-update is disabled for this installation.')
            print('Check STATUSLINE_AUTO_UPDATE and ~/.claude/.statusline_no_update.')
        return False
    lock = _acquire_update_lock()
    if lock is None:
        if foreground:
            print('Updater is busy or its lock is unavailable. Try again later.')
        return False
    cache = {}
    try:
        # Policy or another process's successful check can change after launch.
        if _is_update_disabled():
            return False
        cache = load_update_cache() or {}
        if not foreground and time.time() - cache.get('last_check', 0) < AUTO_UPDATE_CHECK_TTL:
            return True
        if foreground:
            print('Checking for updates...')
        target = Path.home() / '.claude' / 'statusline.py'
        current = target.read_bytes()
        current_hash = hashlib.sha256(current).hexdigest()
        request = Request(AUTO_UPDATE_URL, headers={'User-Agent': 'statusline-autoupdate/1.0'})
        # An ETag describes the downloaded content, not a locally changed or
        # rolled-back file. Sending it then can incorrectly produce HTTP 304.
        if cache.get('etag') and cache.get('content_hash') == current_hash:
            request.add_header('If-None-Match', cache['etag'])
        try:
            with urlopen(request, timeout=10) as response:
                content = response.read(4 * 1024 * 1024 + 1)
                etag = response.headers.get('ETag', '')
        except HTTPError as exc:
            if exc.code != 304 or not request.has_header('If-none-match'):
                raise
            cache['last_check'] = time.time()
            _save_update_cache(cache)
            if foreground:
                print('Already up to date. (304 Not Modified)')
            return True

        if not 1000 <= len(content) <= 4 * 1024 * 1024:
            raise ValueError('downloaded content has an unexpected size')
        source = content.decode('utf-8')
        if not any(line.startswith('#!') and 'python' in line for line in source.splitlines()[:3]):
            raise ValueError('downloaded content has no Python shebang')
        if 'def main()' not in source:
            raise ValueError('downloaded content has no main() function')
        compile(source, '<update>', 'exec')
        new_hash = hashlib.sha256(content).hexdigest()
        if new_hash == current_hash:
            cache.update(last_check=time.time(), etag=etag, content_hash=new_hash)
            _save_update_cache(cache)
            if foreground:
                print('Already up to date. (same content)')
            return True
        if _is_update_disabled():
            report('Update skipped: policy or installation changed during download.')
            return False
        # A failed backup aborts installation. Both writes use this same lock.
        _atomic_write_update_file(target.with_name('statusline.py.backup'), target.read_bytes())
        _atomic_write_update_file(target, content)
        cache.update(last_check=time.time(), last_update=time.time(), etag=etag, content_hash=new_hash)
        _save_update_cache(cache)
        report(f'Updated successfully: hash {new_hash[:12]}')
        if foreground:
            print('Rollback: python3 ~/.claude/statusline.py --rollback')
        return True
    except Exception as exc:
        report(f'Update failed: {exc}')
        cache['last_check'] = time.time()
        _save_update_cache(cache)
        return False
    finally:
        _release_update_lock(lock)


def do_self_update():
    """Background checks honor the same policy and lock as --update."""
    return _run_update()


def do_update_foreground():
    """Explicit checks bypass the refresh interval, but not policy or locking."""
    return _run_update(foreground=True)


def do_rollback():
    """Restore a validated backup under the same lock as all update writers."""
    target = Path.home() / '.claude' / 'statusline.py'
    backup_path = target.with_name('statusline.py.backup')
    if target.is_symlink():
        print('Rollback skipped: the installation is a development symlink.')
        return False
    if not backup_path.exists():
        print(f'No backup found at {backup_path}')
        return False
    lock = _acquire_update_lock()
    if lock is None:
        print('Updater is busy or its lock is unavailable. Try again later.')
        return False
    try:
        content = backup_path.read_bytes()
        compile(content.decode('utf-8'), '<backup>', 'exec')
        if target.is_symlink():
            print('Rollback skipped: the installation changed to a symlink.')
            return False
        _atomic_write_update_file(target, content)
        cache = load_update_cache() or {}
        cache.pop('etag', None)
        cache.update(content_hash='', last_check=time.time())
        _save_update_cache(cache)
        print('Rolled back to backup version.')
        return True
    except Exception as exc:
        print(f'Rollback failed: {exc}')
        return False
    finally:
        _release_update_lock(lock)


# ============================================
# Ratelimit display helpers
# ============================================

def _get_utilization_color(pct):
    """Get color based on utilization percentage."""
    if pct >= 90:
        return f"{Colors.BG_RED}{Colors.BRIGHT_WHITE}"
    elif pct >= 75:
        return Colors.BRIGHT_RED
    elif pct >= 50:
        return Colors.BRIGHT_YELLOW
    return Colors.BRIGHT_GREEN

def get_api_session_time_range(ratelimit_data):
    """Extract 5-hour session time range from API data.
    Returns (start_local_str, end_local_str) like ('20:40', '1:40') or None.
    """
    if not ratelimit_data:
        return None
    five_hour = ratelimit_data.get('five_hour')
    if not five_hour or not five_hour.get('resets_at'):
        return None
    try:
        resets_at = datetime.fromisoformat(five_hour['resets_at'])
        # Window runs from the first message to exactly 5h later (resets_at).
        # Show the actual boundaries — rounding to the hour can place "now"
        # outside the displayed window (e.g. 8:40pm start shown as 9pm).
        end_local = resets_at.astimezone().replace(second=0, microsecond=0)
        start_local = end_local - timedelta(hours=5)

        def fmt_hour(dt):
            # 24h keeps the string short enough for the narrow layouts
            return f"{dt.hour}:{dt.minute:02d}"

        return (fmt_hour(start_local), fmt_hour(end_local))
    except (ValueError, TypeError):
        return None

WEEKLY_TIMELINE_CACHE_TTL = 1800  # 30 minutes: the 7-day scan is the heaviest
WEEKLY_TIMELINE_STALE_MAX = 3600  # serve a stale timeline this long while it rebuilds

def _get_weekly_timeline_cache_file():
    return Path.home() / '.claude' / '.weekly_timeline_cache.json'

def generate_weekly_timeline(ratelimit_data, num_segments=20):
    """Generate timeline of token consumption across the 7-day window.

    Uses resets_at from the API to determine the window, then scans JSONL transcripts
    for token usage in each segment. 20 segments across 7 days (~8.4h each) to match
    Session sparkline width.

    Results are cached with a 5-minute TTL to avoid slow 7-day transcript scans.

    Returns:
        tuple: (timeline list, metered_cost float) — timeline は num_segments 個の
        トークン量、metered_cost は同じ 7 日窓の従量モデル分コスト (USD)
    """
    empty = [0] * num_segments

    seven_day = ratelimit_data.get('seven_day') if ratelimit_data else None
    if not seven_day or not seven_day.get('resets_at'):
        return empty, 0.0

    # Check cache first
    cache_file = _get_weekly_timeline_cache_file()
    try:
        if cache_file.exists():
            with open(cache_file, 'r') as f:
                cached = json.load(f)
            age = time.time() - cached.get('timestamp', 0)
            tl = cached.get('timeline', empty)
            if cached.get('resets_at') == seven_day.get('resets_at') and len(tl) == num_segments:
                if age < WEEKLY_TIMELINE_CACHE_TTL:
                    return tl, cached.get('metered_cost', 0.0)
                # The 7-day scan takes seconds; serve the stale timeline and
                # rebuild it in a detached child rather than blow Claude Code's wait.
                if age < WEEKLY_TIMELINE_STALE_MAX:
                    _run_detached(cache_file.with_suffix('.lock'),
                                  lambda: _write_weekly_timeline(cache_file, seven_day, num_segments))
                    return tl, cached.get('metered_cost', 0.0)
    except (json.JSONDecodeError, OSError):
        pass

    # No usable cache: a foreground scan outlasts Claude Code's wait, gets killed
    # and never writes the cache, so every later run misses too. Build it in
    # the background and show an empty timeline until it lands.
    _run_detached(cache_file.with_suffix('.lock'),
                  lambda: _write_weekly_timeline(cache_file, seven_day, num_segments))
    return empty, 0.0


def _write_weekly_timeline(cache_file, seven_day, num_segments):
    timeline, metered_cost = _scan_weekly_timeline(seven_day['resets_at'], num_segments)

    # Write cache (atomic)
    try:
        tmp = cache_file.with_suffix('.tmp')
        with open(tmp, 'w') as f:
            json.dump({'timestamp': time.time(), 'timeline': timeline,
                       'metered_cost': metered_cost,
                       'resets_at': seven_day.get('resets_at')}, f)
        tmp.rename(cache_file)
    except OSError:
        pass

    return timeline, metered_cost

def _scan_weekly_timeline(resets_at_str, num_segments):
    """Scan JSONL transcripts: token timeline + 従量モデル分コストを同時集計。"""
    timeline = [0] * num_segments
    metered_cost = 0.0
    total_seconds = 7 * 86400
    seg_seconds = total_seconds / num_segments

    try:
        resets_at = datetime.fromisoformat(resets_at_str)
        window_start = resets_at - timedelta(days=7)
        window_start_utc = window_start.astimezone(timezone.utc).replace(tzinfo=None)

        transcript_files = find_all_transcript_files(hours_limit=168)
        processed_hashes = set()

        for transcript_file in transcript_files:
            try:
                with open(transcript_file, 'r') as f:
                    for line in f:
                        try:
                            entry = json.loads(line.strip())
                            if not entry.get('timestamp'):
                                continue

                            entry_type = entry.get('type')
                            usage = None
                            entry_model = None
                            if entry_type == 'assistant':
                                msg = entry.get('message', {})
                                usage = msg.get('usage') if msg else entry.get('usage')
                                entry_model = (msg or {}).get('model')
                            if not usage:
                                continue

                            # message.id first: entry uuid differs per content-block
                            # line of the same response
                            msg_id = (entry.get('message', {}) or {}).get('id') or entry.get('uuid')
                            req_id = entry.get('requestId')
                            if msg_id and req_id:
                                h = f"{msg_id}:{req_id}"
                                if h in processed_hashes:
                                    continue
                                processed_hashes.add(h)

                            ts = datetime.fromisoformat(
                                entry['timestamp'].replace('Z', '+00:00')
                            ).astimezone(timezone.utc).replace(tzinfo=None)

                            if ts < window_start_utc:
                                continue

                            elapsed = (ts - window_start_utc).total_seconds()
                            seg = min(num_segments - 1, int(elapsed / seg_seconds))

                            tokens = usage.get('input_tokens', 0) + usage.get('output_tokens', 0)
                            timeline[seg] += tokens
                            metered_cost += _metered_usage_cost(entry_model, usage)

                        except (json.JSONDecodeError, ValueError, KeyError):
                            continue
            except (FileNotFoundError, PermissionError):
                continue

    except (ValueError, TypeError) as e:
        print(f"[ccsl] weekly scan error: {e}", file=sys.stderr)

    return timeline, metered_cost

def get_weekly_line(ratelimit_data, weekly_timeline=None, sparkline_width=20, metered_cost=None):
    """Generate Weekly line display (Line 4).
    Format: Weekly:  ▁▂▃▅▆▇█▃ [64%] 32m, $34.20, Ext: 23% $11.50/$50

    Args:
        ratelimit_data: Rate limit data dict
        weekly_timeline: Weekly timeline data for sparkline
        sparkline_width: Width of sparkline/progress bar (default: 20)
        metered_cost: 7 日窓の従量モデル分コスト (USD)。None/0 なら非表示
    """
    if not ratelimit_data:
        return None

    seven_day = ratelimit_data.get('seven_day')
    if not seven_day:
        return None

    utilization = seven_day.get('utilization', 0)
    util_color = _get_utilization_color(utilization)

    # Calculate current position within the 7-day window (0.0 = start, 1.0 = reset)
    current_pos = None
    resets_at_str = seven_day.get('resets_at')
    if resets_at_str:
        try:
            resets_at = datetime.fromisoformat(resets_at_str)
            now = datetime.now(timezone.utc)
            week_start = resets_at - timedelta(days=7)
            elapsed = (now - week_start).total_seconds()
            total = 7 * 86400
            current_pos = max(0.0, min(1.0, elapsed / total))
        except (ValueError, TypeError):
            pass

    parts = []
    parts.append(f"{Colors.BRIGHT_CYAN}Weekly:  {Colors.RESET}")
    if weekly_timeline:
        parts.append(create_sparkline(weekly_timeline, width=sparkline_width, current_pos=current_pos))
    else:
        parts.append(create_sparkline([0] * sparkline_width, width=sparkline_width, current_pos=current_pos))
    parts.append(f" {util_color}[{int(utilization)}%]{Colors.RESET}")

    # Time remaining until reset
    resets_at_str = seven_day.get('resets_at')
    if resets_at_str:
        try:
            resets_at = datetime.fromisoformat(resets_at_str)
            now = datetime.now(timezone.utc)
            remaining = resets_at - now
            remaining_seconds = max(0, remaining.total_seconds())
            if remaining_seconds < 3600:
                parts.append(f" {Colors.BRIGHT_WHITE}{int(remaining_seconds / 60)}m{Colors.RESET}")
            elif remaining_seconds < 86400:
                hours = int(remaining_seconds / 3600)
                mins = int((remaining_seconds % 3600) / 60)
                parts.append(f" {Colors.BRIGHT_WHITE}{hours}h{mins:02d}m{Colors.RESET}")
            else:
                days = int(remaining_seconds / 86400)
                hours = int((remaining_seconds % 86400) / 3600)
                mins = int((remaining_seconds % 3600) / 60)
                parts.append(f" {Colors.BRIGHT_WHITE}{days}d{hours}h{mins:02d}m{Colors.RESET}")
        except (ValueError, TypeError):
            pass

    # 7 日窓の従量モデル分コスト (Ext = 財布の現在地、はその後ろで最後尾を維持)
    if metered_cost and metered_cost > 0:
        parts.append(f", {Colors.BRIGHT_YELLOW}${metered_cost:.0f}{Colors.RESET}")

    # Extra usage info
    extra = ratelimit_data.get('extra_usage')
    if extra and extra.get('is_enabled'):
        used = extra.get('used_credits', 0)
        limit = extra.get('monthly_limit', 0)
        # API returns cents — always divide by 100
        used_val = used / 100
        limit_val = limit / 100
        used_str = f"${int(used_val)}" if used_val == int(used_val) else f"${used_val:.2f}"
        limit_str = f"${limit_val:.0f}"
        parts.append(f", {Colors.BRIGHT_YELLOW}Ext:{Colors.RESET}")
        if limit_val > 0:
            pct = int(used_val / limit_val * 100)
            pct_color = _get_utilization_color(pct)
            parts.append(f" {pct_color}{pct}%{Colors.RESET}")
        parts.append(f" {Colors.BRIGHT_WHITE}{used_str}/{limit_str}{Colors.RESET}")

    return "".join(parts)

def get_burn_line(current_session_data=None, session_id=None, block_stats=None, current_block=None, burn_current_pos=None):
    """Generate burn line display (Line 4)

    Creates the Burn line showing session tokens and burn rate.
    Uses 5-hour block timeline data with 15-minute intervals (20 segments).

    Format: "Burn: 14.0M (Rate: 321.1K t/m) [sparkline]"
    
    Args:
        current_session_data: Session data with session tokens
        session_id: Current session ID for sparkline data
        block_stats: Block statistics with burn_timeline data
    Returns:
        str: Formatted burn line for display
    """
    try:
        # Calculate burn rate
        burn_rate = 0
        if current_session_data:
            recent_tokens = current_session_data.get('total_tokens', 0)
            duration = current_session_data.get('duration_seconds', 0)
            if duration > 0:
                burn_rate = (recent_tokens / duration) * 60
        
        
        # 📊 BURN LINE TOKENS: 5-hour window total (from block_stats)
        # ===========================================================
        # 
        # Use 5-hour window total from block statistics
        # This should be ~21M tokens as expected
        #
        block_total_tokens = block_stats.get('total_tokens', 0) if block_stats else 0
        
        # Format session tokens for display (short format for Burn line)
        tokens_formatted = format_token_count_short(block_total_tokens)
        burn_rate_formatted = format_token_count_short(int(burn_rate))
        
        # Generate 5-hour timeline sparkline from REAL message data ONLY
        if block_stats and 'start_time' in block_stats and current_block:
            burn_timeline = generate_real_burn_timeline(block_stats, current_block)
        else:
            burn_timeline = [0] * 20
        
        sparkline = create_sparkline(burn_timeline, width=20, current_pos=burn_current_pos, future_style="bar")
        
        return (f"{Colors.BRIGHT_CYAN}Burn:   {Colors.RESET} {sparkline} "
                f"{Colors.BRIGHT_WHITE}{tokens_formatted} token(w/cache){Colors.RESET}, Rate: {burn_rate_formatted} t/m")

    except Exception as e:
        print(f"[ccsl] burn line error: {e}", file=sys.stderr)
        return f"{Colors.BRIGHT_CYAN}Burn:   {Colors.RESET} {Colors.BRIGHT_WHITE}ERROR{Colors.RESET}"
if __name__ == "__main__":
    main()
