import asyncio
from dataclasses import dataclass, field
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Optional

import discord
from dotenv import dotenv_values, load_dotenv

try:
    import httpx
except ImportError:
    httpx = None

try:
    from google import genai
    from google.genai import types as genai_types
except ImportError:
    genai = None
    genai_types = None

BASE_DIR = Path(__file__).resolve().parent
REPO_DIR = Path(os.getenv("REPO_DIR", str(BASE_DIR.parent.parent))).resolve()
CONVERSATIONS_FILE = BASE_DIR / ".conversations.json"
BG_CONVERSATIONS_FILE = BASE_DIR / ".bg_conversations.json"
MODEL_SETTINGS_FILE = BASE_DIR / ".model_settings.json"
FAST_HISTORY_FILE = BASE_DIR / ".fast_history.json"
ATTACHMENTS_DIR = BASE_DIR / "attachments"

# 1. 本プロジェクトの .env を読み込む
load_dotenv(BASE_DIR / ".env")

# 2. DISCORD_BOT_TOKEN が未設定なら music-automation/.env からトークンのみ共有利用する
TOKEN = os.getenv("DISCORD_BOT_TOKEN")
if not TOKEN:
    fallback_env = REPO_DIR / "projects" / "music-automation" / ".env"
    if fallback_env.exists():
        TOKEN = dotenv_values(fallback_env).get("DISCORD_BOT_TOKEN")

# 監視対象チャンネル名（カンマ区切りまたはプレフィックス対応）
# 例: DISCORD_CHANNEL_NAME="gemini-agent,gemini-agent-2,gemini-sub" または "gemini-" で始まる全チャンネル
_raw_channels = os.getenv("DISCORD_CHANNEL_NAME", "gemini-agent").strip()
TARGET_CHANNELS: set[str] = {c.strip() for c in _raw_channels.split(",") if c.strip()}
TARGET_CHANNEL_PREFIX = os.getenv("DISCORD_CHANNEL_PREFIX", "gemini-").strip()
AGY_BIN = os.getenv("AGY_BIN", "/Users/sasadayuto/.local/bin/agy")
AGY_MODE = os.getenv("AGY_MODE", "accept-edits")
AGY_TIMEOUT_SECONDS = int(os.getenv("AGY_TIMEOUT_SECONDS", "900"))
AGY_BG_TIMEOUT_SECONDS = int(os.getenv("AGY_BG_TIMEOUT_SECONDS", "0"))  # 0 = 時間制限なし
AGY_MAX_BG_JOBS = int(os.getenv("AGY_MAX_BG_JOBS", "5"))
AUTO_MODEL_FAST = "auto-fast"
AUTO_MODEL_PRO = "auto-pro"
AUTO_MODEL_ALIASES = {
    "auto-fast": AUTO_MODEL_FAST,
    "auto:fast": AUTO_MODEL_FAST,
    "fast": AUTO_MODEL_FAST,
    "auto-pro": AUTO_MODEL_PRO,
    "auto:pro": AUTO_MODEL_PRO,
    "pro": AUTO_MODEL_PRO,
}
AGY_MAIN_MODEL_DEFAULT = os.getenv("AGY_MAIN_MODEL", AUTO_MODEL_FAST).strip()
AGY_MAIN_EFFORT_DEFAULT = os.getenv("AGY_MAIN_EFFORT", "low").strip()
AGY_BG_MODEL_DEFAULT = os.getenv("AGY_BG_MODEL", AUTO_MODEL_PRO).strip()
AGY_BG_EFFORT_DEFAULT = os.getenv("AGY_BG_EFFORT", "xhigh").strip()
VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODELS_CACHE_TTL_SECONDS = int(os.getenv("AGY_MODELS_CACHE_TTL", "3600"))
AUTO_GIT_PUSH = os.getenv("AUTO_GIT_PUSH", "true").lower() == "true"

_raw_allowed_ids = os.getenv("DISCORD_ALLOWED_USER_IDS", "").strip()
ALLOWED_USER_IDS: set[int] = {
    int(uid.strip()) for uid in _raw_allowed_ids.split(",") if uid.strip().isdigit()
}

# Discordメッセージの文字数上限(2000文字)に対する安全マージン
MAX_DISCORD_LENGTH = 1900

# 受付係（Groq / Gemini API 軽量モデルによる高速即答・振り分け）設定
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_FAST_MODEL_ENV = os.getenv("GROQ_FAST_MODEL", "").strip()
GROQ_API_BASE = os.getenv("GROQ_API_BASE", "https://api.groq.com/openai/v1").rstrip("/")
GROQ_PREFERRED_MODELS = (
    "llama-3.3-70b-versatile",
    "qwen/qwen3-32b",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "llama-3.1-8b-instant",
)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_FAST_MODEL_ENV = os.getenv("GEMINI_FAST_MODEL", "").strip()
FAST_ROUTER_ENABLED = os.getenv("FAST_ROUTER_ENABLED", "true").lower() == "true"
FAST_ROUTER_TIMEOUT_SECONDS = int(os.getenv("FAST_ROUTER_TIMEOUT_SECONDS", "12"))
FAST_HISTORY_MAX_TURNS = 6
FAST_HANDOFF_MAX_TURNS = 10

_fast_router_enabled_runtime: bool = FAST_ROUTER_ENABLED
_groq_model_cache: Optional[list[str]] = None
_groq_model_cache_at: float = 0.0
_fast_model_cache: Optional[list[str]] = None
_fast_model_cache_at: float = 0.0
_fast_history: dict[str, list[tuple[str, str]]] = {}
_pending_handoff: dict[str, list[tuple[str, str]]] = {}
_fast_state_loaded: bool = False
_repo_index_cache: str = ""
_repo_index_cache_at: float = 0.0
REPO_INDEX_CACHE_TTL_SECONDS = 600

intents = discord.Intents.default()
intents.message_content = True

client = discord.Client(intents=intents)
_agent_lock: Optional[asyncio.Lock] = None
_git_lock: Optional[asyncio.Lock] = None
current_agy_proc: Optional[asyncio.subprocess.Process] = None
stop_requested: bool = False
_cached_models: list[str] = []
_cached_models_ts: float = 0.0
_models_lock: Optional[asyncio.Lock] = None


@dataclass
class BgJob:
    job_id: int
    prompt_summary: str
    channel_name: str
    started_at: float
    status: str = "running"  # running / done / error / cancelled
    finished_at: Optional[float] = None
    conversation_id: Optional[str] = None
    proc: Optional[asyncio.subprocess.Process] = None
    task: Optional[asyncio.Task] = None
    cancel_requested: bool = False
    result_note: str = ""


bg_jobs: dict[int, BgJob] = {}
next_bg_job_id: int = 1


def get_agent_lock() -> asyncio.Lock:
    """実行中のイベントループに紐づく asyncio.Lock を返す（Python 3.9互換）"""
    global _agent_lock
    if _agent_lock is None:
        _agent_lock = asyncio.Lock()
    return _agent_lock


def get_git_lock() -> asyncio.Lock:
    """表チャットと裏エージェントの git 操作衝突を防ぐ Lock を返す"""
    global _git_lock
    if _git_lock is None:
        _git_lock = asyncio.Lock()
    return _git_lock


def load_bg_conversations() -> dict[str, str]:
    """裏エージェントID(文字列)ごとの conversation_id を読み込む"""
    if not BG_CONVERSATIONS_FILE.exists():
        return {}
    try:
        data = json.loads(BG_CONVERSATIONS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_bg_conversations(data: dict[str, str]) -> None:
    """裏エージェントIDごとの conversation_id を保存する"""
    BG_CONVERSATIONS_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def init_next_bg_job_id() -> None:
    """再起動後もジョブ番号が重複しないよう保存済み最大ID+1から開始する"""
    global next_bg_job_id
    saved = load_bg_conversations()
    numeric_ids = [int(k) for k in saved.keys() if k.isdigit()]
    if numeric_ids:
        next_bg_job_id = max(numeric_ids) + 1


def format_elapsed(seconds: int) -> str:
    """経過秒数を読みやすい日本語表記にする"""
    if seconds < 60:
        return f"{seconds}秒"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}分{sec}秒"
    hours, rem_min = divmod(minutes, 60)
    return f"{hours}時間{rem_min}分"


def parse_bg_command(raw_text: str) -> Optional[tuple[Optional[int], str]]:
    """
    !bg / !裏 コマンドを解析する。
    一致しない場合は None。
    一致した場合は (継続するジョブ番号 or None, 指示本文) を返す。
    例:
      '!bg Web碁盤を設計して'     -> (None, 'Web碁盤を設計して')
      '!bg #2 続きをお願い'       -> (2, '続きをお願い')
      '!bg' (添付ファイルのみ)    -> (None, '')
    """
    normalized = raw_text.strip()
    if normalized.startswith("！"):
        normalized = "!" + normalized[1:]
    match = re.match(r"^!(?:bg|裏)(?:\s+(.*))?$", normalized, flags=re.IGNORECASE | re.DOTALL)
    if not match:
        return None
    rest = (match.group(1) or "").strip()
    resume_match = re.match(r"^#(\d+)(?:\s+(.*))?$", rest, flags=re.DOTALL)
    if resume_match:
        return int(resume_match.group(1)), (resume_match.group(2) or "").strip()
    return None, rest


def load_model_settings() -> dict[str, str]:
    """表チャット・裏エージェントごとのモデル＆思考量(effort)設定を読み込む"""
    defaults = {
        "main_model": AGY_MAIN_MODEL_DEFAULT,
        "main_effort": AGY_MAIN_EFFORT_DEFAULT,
        "bg_model": AGY_BG_MODEL_DEFAULT,
        "bg_effort": AGY_BG_EFFORT_DEFAULT,
    }
    if not MODEL_SETTINGS_FILE.exists():
        return defaults
    try:
        saved = json.loads(MODEL_SETTINGS_FILE.read_text(encoding="utf-8"))
        if isinstance(saved, dict):
            for k in defaults:
                if k in saved and isinstance(saved[k], str):
                    defaults[k] = saved[k].strip()
    except Exception:
        pass
    return defaults


def save_model_settings(settings: dict[str, str]) -> None:
    """表チャット・裏エージェントごとのモデル＆思考量設定を保存する"""
    MODEL_SETTINGS_FILE.write_text(
        json.dumps(settings, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def normalize_model_setting(value: str) -> str:
    """モデル設定文字列を正規化する（auto系エイリアスの統一など）"""
    v = value.strip()
    return AUTO_MODEL_ALIASES.get(v.lower(), v)


def format_model_profile(model: str, effort: str, resolved_model: Optional[str] = None) -> str:
    """モデル名と思考量の表示用ラベルを返す"""
    m = model if model else "標準(default)"
    e = effort if effort else "標準(default)"
    if resolved_model and resolved_model != model:
        return f"model=`{m}` (→ `{resolved_model}`) / effort=`{e}`"
    return f"model=`{m}` / effort=`{e}`"


def format_model_settings_summary(settings: Optional[dict[str, str]] = None) -> str:
    """現在の表・裏モデル設定のサマリー文字列を返す"""
    s = settings or load_model_settings()
    main_label = format_model_profile(s["main_model"], s["main_effort"])
    bg_label = format_model_profile(s["bg_model"], s["bg_effort"])
    return f"- 💬 表チャット（普段の会話・音声）: {main_label}\n- 🚀 裏エージェント（`!bg` 開発・設計）: {bg_label}"


def get_models_lock() -> asyncio.Lock:
    global _models_lock
    if _models_lock is None:
        _models_lock = asyncio.Lock()
    return _models_lock


def parse_agy_models_output(output: str) -> list[str]:
    """`agy models` の標準出力から利用可能なモデルID一覧を抽出する"""
    models: list[str] = []
    seen: set[str] = set()
    for raw_line in output.splitlines():
        # スピナー制御文字(\r)を含む行の最後のセグメントを取り出す
        line = raw_line.split("\r")[-1].strip()
        if not line:
            continue
        first_token = line.split()[0]
        if first_token in ("Fetching", "available", "models..."):
            continue
        if re.match(r"^[a-z0-9][a-z0-9._-]+$", first_token) and "-" in first_token:
            if first_token not in seen:
                seen.add(first_token)
                models.append(first_token)
    return models


def _extract_gemini_version(model_id: str) -> tuple[int, ...]:
    """gemini-X(.Y)-... から比較用のバージョンタプルを抽出する"""
    m = re.match(r"^gemini-(\d+(?:\.\d+)?)(?:-|$)", model_id.lower())
    if not m:
        return (0, 0)
    parts = [int(p) for p in m.group(1).split(".")]
    while len(parts) < 2:
        parts.append(0)
    return tuple(parts)


def select_best_gemini_model(
    available_models: list[str],
    mode: str,
    preferred_effort: str = "",
) -> Optional[str]:
    """
    利用可能なモデル一覧から、目的（auto-fast / auto-pro）に合った
    最新バージョンの Gemini モデルを自動選択する。
    """
    candidates = [
        m for m in available_models
        if m.lower().startswith("gemini-") and "orchestrator" not in m.lower()
    ]
    if not candidates:
        return None

    if mode == AUTO_MODEL_FAST:
        tier_weights = {
            "hydrogen": 60,
            "flash": 50,
            "lite": 40,
            "mini": 35,
            "carbon": 20,
            "argon": 15,
            "pro": 10,
            "neon": 5,
            "ultra": 5,
        }
        default_effort_weights = {
            "low": 50,
            "medium": 40,
            "high": 30,
            "": 20,
            "xhigh": 10,
            "max": 5,
        }
    else:  # AUTO_MODEL_PRO
        tier_weights = {
            "neon": 60,
            "ultra": 55,
            "pro": 50,
            "carbon": 35,
            "argon": 25,
            "hydrogen": 10,
            "flash": 10,
        }
        default_effort_weights = {
            "xhigh": 50,
            "high": 45,
            "max": 40,
            "medium": 30,
            "": 20,
            "low": 10,
        }

    pref = preferred_effort.strip().lower()

    def score(model_id: str) -> tuple[tuple[int, ...], int, int]:
        low_id = model_id.lower()
        version = _extract_gemini_version(low_id)

        tier_score = 0
        for kw, w in tier_weights.items():
            if f"-{kw}-" in low_id or low_id.endswith(f"-{kw}"):
                tier_score = max(tier_score, w)

        suffix_effort = ""
        for eff in VALID_EFFORTS:
            if low_id.endswith(f"-{eff}"):
                suffix_effort = eff
                break

        if pref and suffix_effort == pref:
            effort_score = 100
        else:
            effort_score = default_effort_weights.get(suffix_effort, 15)

        return (version, tier_score, effort_score)

    return max(candidates, key=score)


async def get_available_models(force_refresh: bool = False) -> list[str]:
    """`agy models` を実行して利用可能モデル一覧を取得する（TTLキャッシュ付き）"""
    global _cached_models, _cached_models_ts
    now = time.monotonic()
    if not force_refresh and _cached_models and (now - _cached_models_ts) < MODELS_CACHE_TTL_SECONDS:
        return list(_cached_models)

    async with get_models_lock():
        now = time.monotonic()
        if not force_refresh and _cached_models and (now - _cached_models_ts) < MODELS_CACHE_TTL_SECONDS:
            return list(_cached_models)

        if not os.path.exists(AGY_BIN):
            return list(_cached_models)

        env = os.environ.copy()
        env["PATH"] = f"{Path(AGY_BIN).parent}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        try:
            proc = await asyncio.create_subprocess_exec(
                AGY_BIN,
                "models",
                cwd=str(REPO_DIR),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=25)
            out_txt = out_b.decode("utf-8", errors="replace")
            parsed = parse_agy_models_output(out_txt)
            if parsed:
                _cached_models = parsed
                _cached_models_ts = time.monotonic()
                return list(_cached_models)
        except Exception as e:
            print(f"⚠️ agy models 取得失敗: {e}")

    return list(_cached_models)


async def resolve_model_for_run(
    configured_model: str,
    configured_effort: str,
    force_refresh: bool = False,
) -> tuple[str, str]:
    """
    設定されたモデル名（auto-fast / auto-pro / 固定名 / 空文字）を
    実際に `agy --model` へ渡すモデルIDへ解決する。
    戻り値: (実モデルID または "", 表示用解決名)
    """
    norm = normalize_model_setting(configured_model)
    if not norm:
        return "", "標準(default)"

    available = await get_available_models(force_refresh=force_refresh)

    if norm in (AUTO_MODEL_FAST, AUTO_MODEL_PRO):
        if available:
            chosen = select_best_gemini_model(available, norm, configured_effort)
            if chosen:
                return chosen, chosen
        # 取得失敗時は --model を渡さず agy 標準にフォールバック
        return "", "標準(fallback)"

    # 固定モデル名が指定されている場合でも、一覧に存在しなければ標準へフォールバック
    if available and norm not in available:
        print(f"⚠️ 指定モデル '{norm}' が agy models に存在しないため標準(default)へフォールバックします。")
        return "", f"標準(fallback: '{norm}' 不在)"

    return norm, norm


async def format_model_settings_summary_async(
    settings: Optional[dict[str, str]] = None,
    force_refresh: bool = False,
) -> str:
    """実解決モデル名付きの表・裏モデル設定サマリーを返す"""
    s = settings or load_model_settings()
    main_actual, _ = await resolve_model_for_run(s["main_model"], s["main_effort"], force_refresh=force_refresh)
    bg_actual, _ = await resolve_model_for_run(s["bg_model"], s["bg_effort"], force_refresh=force_refresh)
    main_label = format_model_profile(s["main_model"], s["main_effort"], main_actual or None)
    bg_label = format_model_profile(s["bg_model"], s["bg_effort"], bg_actual or None)
    return f"- 💬 表チャット（普段の会話・音声）: {main_label}\n- 🚀 裏エージェント（`!bg` 開発・設計）: {bg_label}"


def load_conversations() -> dict[str, str]:
    """チャンネル/スレッドIDごとの会話ID(conversation_id)を読み込む"""
    if not CONVERSATIONS_FILE.exists():
        return {}
    try:
        data = json.loads(CONVERSATIONS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_conversations(data: dict[str, str]) -> None:
    """チャンネル/スレッドIDごとの会話IDを保存する"""
    CONVERSATIONS_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def is_channel_name_matched(name: Optional[str]) -> bool:
    """チャンネル名が監視対象（完全一致またはプレフィックス gemini-）に合致するか判定する"""
    if not name:
        return False
    if name in TARGET_CHANNELS:
        return True
    if TARGET_CHANNEL_PREFIX and name.startswith(TARGET_CHANNEL_PREFIX):
        return True
    return False


def is_target_channel(channel: discord.abc.Messageable) -> bool:
    """監視対象チャンネル（またはその配下のスレッド）かを判定する"""
    if isinstance(channel, discord.Thread):
        parent = channel.parent
        return parent is not None and is_channel_name_matched(getattr(parent, "name", None))
    return is_channel_name_matched(getattr(channel, "name", None))


def is_authorized_user(message: discord.Message) -> bool:
    """
    実行を許可するユーザーかを判定する。
    DISCORD_ALLOWED_USER_IDS が未設定の場合は、サーバー所有者(Owner)のみ許可する。
    """
    if message.guild is None:
        return False
    if ALLOWED_USER_IDS:
        return message.author.id in ALLOWED_USER_IDS
    return message.author.id == message.guild.owner_id


def run_git(args: list[str]) -> tuple[int, str, str]:
    """my-lab リポジトリ内で git コマンドを同期実行する"""
    res = subprocess.run(
        ["git", *args],
        cwd=str(REPO_DIR),
        capture_output=True,
        text=True,
    )
    return res.returncode, res.stdout.strip(), res.stderr.strip()


def sync_git_before() -> Optional[str]:
    """作業ツリーがクリーンな場合のみ origin/main から最新を取得する"""
    code, status_out, _ = run_git(["status", "--porcelain"])
    if code == 0 and not status_out:
        pull_code, _, pull_err = run_git(["pull", "--rebase", "origin", "main"])
        if pull_code != 0:
            return f"事前 git pull 警告: {pull_err}"
    return None


def commit_and_push_changes(
    instruction_summary: str, scope: str = "discord-agent"
) -> tuple[bool, str, list[str]]:
    """
    作業ツリーに変更があれば自動でコミット＆プッシュする。
    戻り値: (プッシュを実行したか, ステータスメッセージ, 変更ファイル一覧)
    """
    code, status_out, err_out = run_git(["status", "--porcelain"])
    if code != 0:
        return False, f"git status 失敗: {err_out}", []

    if not status_out:
        return False, "ファイルの変更はありませんでした。", []

    changed_files = [line[3:].strip() for line in status_out.splitlines() if line.strip()]

    add_code, _, add_err = run_git(["add", "-A"])
    if add_code != 0:
        return False, f"git add 失敗: {add_err}", changed_files

    short_prompt = instruction_summary.replace("\n", " ")[:40]
    commit_msg = f"chore({scope}): {short_prompt}"
    commit_code, _, commit_err = run_git(["commit", "-m", commit_msg])
    if commit_code != 0:
        return False, f"git commit 失敗: {commit_err}", changed_files

    push_code, _, push_err = run_git(["push", "origin", "main"])
    if push_code != 0:
        return False, f"git push 失敗（ローカルにはコミット済み）: {push_err}", changed_files

    return True, "GitHub (`origin/main`) へ自動反映しました。", changed_files


def extract_json_result(stdout_text: str) -> Optional[dict]:
    """agy の標準出力から JSON 結果行を抽出する"""
    for line in reversed(stdout_text.splitlines()):
        line = line.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            parsed = json.loads(line)
            if isinstance(parsed, dict) and ("response" in parsed or "status" in parsed):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


async def run_agy_prompt(
    prompt: str,
    conversation_id: Optional[str],
    timeout_seconds: Optional[int] = None,
    bg_job: Optional[BgJob] = None,
) -> tuple[bool, str, Optional[str]]:
    """
    Antigravity CLI (agy) を非同期サブプロセスとして実行する。
    bg_job が指定された場合はバックグラウンド専属エージェントとして独立実行する。
    timeout_seconds=0 の場合は時間制限なし（完了まで待機）。
    戻り値: (成功フラグ, AIからの返答またはエラー内容, 新しいconversation_id)
    """
    if not os.path.exists(AGY_BIN):
        return False, f"`{AGY_BIN}` が見つかりません。", conversation_id

    effective_timeout = AGY_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds

    bg_note = ""
    if bg_job is not None:
        bg_note = (
            f"あなたはバックグラウンド専属エージェント（ジョブ #{bg_job.job_id}）として起動されました。"
            "時間に余裕があるため、必要に応じて調査・複数視点の検討（サブエージェント活用等）を丁寧に行い、"
            "わかりやすい成果物を my-lab 配下に残してください。\n"
        )

    wrapped_prompt = (
        "あなたは my-lab リポジトリの専属エンジニアです。"
        "リポジトリ内の AGENTS.md のルールに従い、簡潔でわかりやすい日本語で回答してください。"
        "ファイルの作成・編集が必要な場合は my-lab 配下に対して直接実行してください"
        "（git commit / git push は呼び出し元のボットが自動で行うため、あなたが実行する必要はありません）。\n"
        f"{bg_note}\n"
        f"【ユーザーからの指示】\n{prompt}"
    )

    settings = load_model_settings()
    configured_model = settings["bg_model"] if bg_job is not None else settings["main_model"]
    selected_effort = settings["bg_effort"] if bg_job is not None else settings["main_effort"]

    env = os.environ.copy()
    env["PATH"] = f"{Path(AGY_BIN).parent}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

    global current_agy_proc, stop_requested
    if bg_job is None:
        stop_requested = False

    selected_model, _ = await resolve_model_for_run(configured_model, selected_effort, force_refresh=False)

    for attempt in range(2):
        cmd = [
            AGY_BIN,
            "-p",
            wrapped_prompt,
            "--output-format",
            "json",
            "--mode",
            AGY_MODE,
            "--sandbox",
            "--dangerously-skip-permissions",
            "--print-timeout",
            f"{effective_timeout}s",
        ]
        if selected_model:
            cmd.extend(["--model", selected_model])
        if selected_effort:
            cmd.extend(["--effort", selected_effort])
        if conversation_id:
            cmd.extend(["--conversation", conversation_id])

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(REPO_DIR),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        if bg_job is not None:
            bg_job.proc = proc
        else:
            current_agy_proc = proc

        try:
            if effective_timeout > 0:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    proc.communicate(),
                    timeout=effective_timeout + 30,
                )
            else:
                stdout_bytes, stderr_bytes = await proc.communicate()
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return False, f"タイムアウト（{effective_timeout}秒）により処理を中断しました。", conversation_id
        finally:
            if bg_job is not None:
                bg_job.proc = None
            else:
                current_agy_proc = None

        was_cancelled = bg_job.cancel_requested if bg_job is not None else stop_requested
        if was_cancelled:
            return False, "__STOPPED_BY_USER__", conversation_id

        stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()

        parsed = extract_json_result(stdout_text)
        new_conv_id = (parsed.get("conversation_id") if parsed else None) or conversation_id
        if proc.returncode != 0:
            detail = stderr_text or stdout_text or f"終了コード: {proc.returncode}"
            lower_detail = detail.lower()
            is_model_err = any(
                kw in lower_detail
                for kw in ("model", "not found", "unknown", "invalid", "deprecated", "unsupported")
            )
            if attempt == 0 and selected_model and is_model_err:
                refreshed_model, _ = await resolve_model_for_run(
                    configured_model, selected_effort, force_refresh=True
                )
                next_model = refreshed_model if refreshed_model != selected_model else ""
                print(
                    f"⚠️ モデル '{selected_model}' でエラーが発生したため "
                    f"'{next_model or '標準(default)'}' へ切り替えて再試行します。"
                )
                selected_model = next_model
                continue

            if "print_timeout" in detail or "DEADLINE_EXCEEDED" in detail:
                partial_resp = ((parsed or {}).get("response") or "").strip()
                msg = (
                    f"作業が {effective_timeout}秒 を超えたため一時中断しました。\n"
                    "「続きをお願い」と送れば、同じ会話の途中から再開できます。"
                )
                if partial_resp:
                    msg += f"\n\n【途中までの出力】\n{partial_resp[:1200]}"
                return False, msg, new_conv_id
            return False, f"agy 実行エラー:\n```\n{detail[:1500]}\n```", new_conv_id

        if parsed:
            new_conv_id = parsed.get("conversation_id") or conversation_id
            status = parsed.get("status", "")
            response_text = (parsed.get("response") or "").strip()
            denied = parsed.get("denied_actions") or []
            if status and status != "SUCCESS":
                return False, f"agy ステータス異常 ({status}): {response_text or stderr_text}", new_conv_id
            if not response_text:
                detail = stderr_text or (f"拒否された操作: {denied}" if denied else "詳細不明")
                return False, f"応答テキストが空でした。\n```\n{detail[:1000]}\n```", new_conv_id
            return True, response_text, new_conv_id

        # JSON解析できない場合のフォールバック
        if stdout_text:
            return True, stdout_text, conversation_id
        return False, f"応答の解析に失敗しました。\n{stderr_text[:1000]}", conversation_id

    return False, "agy の実行に失敗しました。", conversation_id


def split_message(text: str, limit: int = MAX_DISCORD_LENGTH) -> list[str]:
    """2000文字を超える長文を行単位で分割する"""
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0

    for line in text.splitlines(keepends=True):
        if len(line) > limit:
            if current_lines:
                chunks.append("".join(current_lines).rstrip())
                current_lines = []
                current_len = 0
            for i in range(0, len(line), limit):
                chunks.append(line[i : i + limit])
            continue

        if current_len + len(line) > limit:
            chunks.append("".join(current_lines).rstrip())
            current_lines = [line]
            current_len = len(line)
        else:
            current_lines.append(line)
            current_len += len(line)

    if current_lines:
        chunks.append("".join(current_lines).rstrip())

    return [c for c in chunks if c]


async def send_long_reply(message: discord.Message, text: str) -> None:
    """最初のメッセージは返信(reply)、続きは同じチャンネルに連投する"""
    chunks = split_message(text)
    if not chunks:
        return
    await message.reply(chunks[0], mention_author=False)
    for chunk in chunks[1:]:
        await message.channel.send(chunk)


def estimate_duration_label(prompt: str) -> str:
    """依頼内容の長さやキーワードから予測所要時間の目安を返す"""
    heavy_keywords = (
        "作成", "作って", "実装", "構築", "テスト", "修正", "設計",
        "リポジトリ", "ウィジェット", "アプリ", "スクリプト", "変更",
    )
    has_heavy_kw = any(kw in prompt for kw in heavy_keywords)
    if len(prompt) > 250 or (has_heavy_kw and len(prompt) > 100):
        return "約1〜3分"
    if has_heavy_kw or len(prompt) > 80:
        return "約30秒〜2分"
    return "約10〜30秒"


async def update_progress_loop(
    status_msg: discord.Message,
    estimate_label: str,
    started_at: float,
    stop_event: asyncio.Event,
) -> None:
    """処理中に15秒ごとに経過時間を受付メッセージへ上書き表示する"""
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=15)
            break
        except asyncio.TimeoutError:
            elapsed = int(time.monotonic() - started_at)
            try:
                await status_msg.edit(
                    content=f"⏳ Mac mini の `agy` が作業中です...（経過: **{elapsed}秒** / 目安: {estimate_label}）"
                )
            except Exception:
                pass


async def save_attachments_and_build_prompt(message: discord.Message, raw_prompt: str) -> str:
    """添付ファイルがあればローカルに保存し、プロンプトにファイルパスを追記して返す"""
    saved_attachments: list[Path] = []
    if message.attachments:
        ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
        for idx, att in enumerate(message.attachments):
            safe_name = f"{message.id}_{idx}_{Path(att.filename).name}"
            dest_path = ATTACHMENTS_DIR / safe_name
            try:
                await att.save(dest_path)
                saved_attachments.append(dest_path)
            except Exception as e:
                print(f"⚠️ 添付ファイル保存失敗 ({att.filename}): {e}")

    prompt_for_agy = raw_prompt or "添付されたファイルを確認してください。"
    if saved_attachments:
        att_lines = "\n".join(f"- {p}" for p in saved_attachments)
        prompt_for_agy += (
            "\n\n【添付ファイル（read_file ツール等で直接読み取ってください）】\n"
            f"{att_lines}"
        )
    return prompt_for_agy


def get_running_bg_jobs() -> list[BgJob]:
    """現在実行中の裏エージェント一覧を返す"""
    return [j for j in bg_jobs.values() if j.status == "running"]


async def execute_bg_job(
    job: BgJob,
    message: discord.Message,
    prompt_for_agy: str,
    summary_for_git: str,
) -> None:
    """裏エージェントを独立タスクとして実行し、完了時に Discord へ通知する"""
    try:
        async with get_git_lock():
            pull_warn = await asyncio.to_thread(sync_git_before)
            if pull_warn:
                print(f"⚠️ [bg #{job.job_id}] {pull_warn}")

        ok, reply_text, new_conv_id = await run_agy_prompt(
            prompt_for_agy,
            job.conversation_id,
            timeout_seconds=AGY_BG_TIMEOUT_SECONDS,
            bg_job=job,
        )

        if new_conv_id:
            job.conversation_id = new_conv_id
            bg_convs = load_bg_conversations()
            bg_convs[str(job.job_id)] = new_conv_id
            save_bg_conversations(bg_convs)

        job.finished_at = time.monotonic()
        elapsed_label = format_elapsed(int(job.finished_at - job.started_at))

        if reply_text == "__STOPPED_BY_USER__":
            job.status = "cancelled"
            job.result_note = f"中断 ({elapsed_label})"
            await message.reply(
                f"🛑 **裏エージェント #{job.job_id}** を中断しました（経過: **{elapsed_label}**）。",
                mention_author=False,
            )
            return

        footer = ""
        changed_files: list[str] = []
        if ok and AUTO_GIT_PUSH:
            async with get_git_lock():
                pushed, git_msg, changed_files = await asyncio.to_thread(
                    commit_and_push_changes,
                    summary_for_git or "bg-task",
                    f"discord-bg-#{job.job_id}",
                )
            if changed_files:
                files_preview = ", ".join(f"`{f}`" for f in changed_files[:8])
                if len(changed_files) > 8:
                    files_preview += f" ほか{len(changed_files) - 8}件"
                icon = "📦" if pushed else "⚠️"
                footer = f"\n\n---\n{icon} {git_msg}\n変更ファイル: {files_preview}"

        job.status = "done" if ok else "error"
        job.result_note = f"{'完了' if ok else 'エラー'} ({elapsed_label})"

        header = (
            f"✅ **裏エージェント #{job.job_id} が完了しました！**（所要時間: **{elapsed_label}**）\n"
            f"*(続きを指示するときは `!bg #{job.job_id} <指示>` と送れます)*\n\n"
            if ok
            else f"⚠️ **裏エージェント #{job.job_id} でエラーが発生しました**（経過: **{elapsed_label}**）\n\n"
        )
        await send_long_reply(message, f"{header}{reply_text}{footer}")

        # bot.py 自身が更新され、他に実行中の裏ジョブがない場合のみ自動再起動
        if any("discord-ai-agent/bot.py" in f for f in changed_files):
            if not get_running_bg_jobs():
                print("🔄 [bg] bot.py の更新を検知したため、プロセスを再起動します...")
                os._exit(0)
            else:
                await message.channel.send(
                    "ℹ️ `bot.py` が更新されましたが、他に実行中の裏エージェントがあるため自動再起動を見送りました。完了後に `!restart` で反映できます。"
                )
    except Exception as e:
        job.finished_at = time.monotonic()
        job.status = "error"
        job.result_note = f"例外: {e}"
        elapsed_label = format_elapsed(int(job.finished_at - job.started_at))
        print(f"❌ [bg #{job.job_id}] 例外発生: {e}")
        try:
            await message.reply(
                f"⚠️ **裏エージェント #{job.job_id}** の実行中に予期しないエラーが発生しました（経過: **{elapsed_label}**）:\n```\n{str(e)[:1200]}\n```",
                mention_author=False,
            )
        except Exception:
            pass


def _ensure_fast_state_loaded() -> None:
    """受付係の会話履歴と未申し送りキューをローカルJSONから一度だけ読み込む。"""
    global _fast_state_loaded
    if _fast_state_loaded:
        return
    _fast_state_loaded = True
    if not FAST_HISTORY_FILE.exists():
        return
    try:
        raw = json.loads(FAST_HISTORY_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return
        for ch_key, entry in raw.items():
            if not isinstance(entry, dict):
                continue
            hist = entry.get("history")
            if isinstance(hist, list):
                _fast_history[str(ch_key)] = [
                    (str(pair[0]), str(pair[1]))
                    for pair in hist[-FAST_HISTORY_MAX_TURNS:]
                    if isinstance(pair, (list, tuple)) and len(pair) == 2
                ]
            pend = entry.get("pending_handoff")
            if isinstance(pend, list):
                _pending_handoff[str(ch_key)] = [
                    (str(pair[0]), str(pair[1]))
                    for pair in pend[-FAST_HANDOFF_MAX_TURNS:]
                    if isinstance(pair, (list, tuple)) and len(pair) == 2
                ]
    except Exception as e:
        print(f"⚠️ .fast_history.json 読み込み失敗: {e}")


def _save_fast_state() -> None:
    """受付係の会話履歴と未申し送りキューをローカルJSONへ永続化する。"""
    all_keys = set(_fast_history.keys()) | set(_pending_handoff.keys())
    payload = {}
    for ch_key in all_keys:
        h = _fast_history.get(ch_key, [])[-FAST_HISTORY_MAX_TURNS:]
        p = _pending_handoff.get(ch_key, [])[-FAST_HANDOFF_MAX_TURNS:]
        if h or p:
            payload[ch_key] = {
                "history": [[u, a] for u, a in h],
                "pending_handoff": [[u, a] for u, a in p],
            }
    try:
        FAST_HISTORY_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        print(f"⚠️ .fast_history.json 保存失敗: {e}")


def record_fast_turn(channel_key: str, user_text: str, reply_text: str) -> None:
    """受付係の1往復を直近履歴と未申し送りキューの両方に記録する。"""
    _ensure_fast_state_loaded()
    u_val = (user_text or "[画像]").strip()[:600]
    a_val = (reply_text or "").strip()[:800]
    hist = _fast_history.setdefault(channel_key, [])
    hist.append((u_val, a_val))
    if len(hist) > FAST_HISTORY_MAX_TURNS:
        del hist[:-FAST_HISTORY_MAX_TURNS]

    pend = _pending_handoff.setdefault(channel_key, [])
    pend.append((u_val, a_val))
    if len(pend) > FAST_HANDOFF_MAX_TURNS:
        del pend[:-FAST_HANDOFF_MAX_TURNS]
    _save_fast_state()


def record_agy_turn_to_fast_history(channel_key: str, user_text: str, reply_text: str) -> None:
    """agy の対応結果を受付係の直近履歴にも共有する（未申し送りキューには入れない）。"""
    _ensure_fast_state_loaded()
    u_val = (user_text or "[添付ファイル]").strip()[:400]
    a_val = (reply_text or "").strip()[:500]
    if not a_val:
        return
    hist = _fast_history.setdefault(channel_key, [])
    hist.append((u_val, a_val))
    if len(hist) > FAST_HISTORY_MAX_TURNS:
        del hist[:-FAST_HISTORY_MAX_TURNS]
    _save_fast_state()


def get_pending_handoff(channel_key: str) -> list[tuple[str, str]]:
    """指定チャンネルで agy にまだ引き継がれていない受付係との会話一覧を返す。"""
    _ensure_fast_state_loaded()
    return list(_pending_handoff.get(channel_key, []))


def clear_pending_handoff(channel_key: str) -> None:
    """指定チャンネルの未申し送りキューをクリアする。"""
    _ensure_fast_state_loaded()
    if channel_key in _pending_handoff:
        _pending_handoff.pop(channel_key, None)
        _save_fast_state()


def clear_fast_channel_state(channel_key: str) -> None:
    """指定チャンネルの受付係履歴と未申し送りキューをすべてクリアする。"""
    _ensure_fast_state_loaded()
    changed = False
    if channel_key in _fast_history:
        _fast_history.pop(channel_key, None)
        changed = True
    if channel_key in _pending_handoff:
        _pending_handoff.pop(channel_key, None)
        changed = True
    if changed:
        _save_fast_state()


def prepend_pending_handoff_to_prompt(prompt: str, pending: list[tuple[str, str]]) -> str:
    """未申し送りの受付係会話がある場合、agy 向けプロンプトの先頭に自動添付する。"""
    if not pending:
        return prompt
    lines = ["[直前に受付係（高速AI）とやり取りしていた会話ログ（自動申し送り・未引き継ぎ分）]"]
    for idx, (u_msg, a_msg) in enumerate(pending, start=1):
        lines.append(f"({idx}) ユーザー: {u_msg}")
        lines.append(f"({idx}) 受付係: {a_msg}")
    lines.append("---")
    lines.append("[上記の流れを踏まえた今回のユーザー指示]")
    lines.append(prompt)
    return "\n".join(lines)


def _get_repo_project_index_summary() -> str:
    """projects/ フォルダ名と handoff-log.md の見出しから、受付係用の軽量プロジェクト一覧を動的生成する。"""
    global _repo_index_cache, _repo_index_cache_at
    now = time.monotonic()
    if _repo_index_cache and (now - _repo_index_cache_at) < REPO_INDEX_CACHE_TTL_SECONDS:
        return _repo_index_cache

    lines: list[str] = [
        "- ユーザー端末・基盤: Mac mini (母艦), Galaxy S26 Ultra, Galaxy Tab S11, Galaxy Watch (Wear OS), Tailscale, Discord (#gemini-agent / #mac-control)"
    ]

    projects_dir = REPO_DIR / "projects"
    proj_items: list[str] = []
    if projects_dir.is_dir():
        for child in sorted(projects_dir.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            title = ""
            readme = child / "README.md"
            if readme.is_file():
                try:
                    for raw_line in readme.read_text(encoding="utf-8", errors="ignore").splitlines():
                        s = raw_line.strip()
                        if s.startswith("#"):
                            title = s.lstrip("#").strip()[:60]
                            break
                except Exception:
                    pass
            proj_items.append(f"{child.name} ({title})" if title else child.name)
    if proj_items:
        lines.append("- projects/ 配下: " + " / ".join(proj_items[:15]))

    handoff_file = REPO_DIR / "ai-context" / "handoff-log.md"
    headings: list[str] = []
    if handoff_file.is_file():
        try:
            seen: set[str] = set()
            for raw_line in handoff_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                if raw_line.startswith("## "):
                    h = raw_line[3:].strip()[:80]
                    if h and h not in seen:
                        seen.add(h)
                        headings.append(h)
        except Exception:
            pass
    if headings:
        lines.append("- 過去・稼働中プロジェクト見出し:\n  - " + "\n  - ".join(headings[:15]))

    summary = "\n".join(lines)
    _repo_index_cache = summary
    _repo_index_cache_at = now
    return summary


def _build_fast_reception_system_prompt() -> str:
    project_index = _get_repo_project_index_summary()
    return (
        "あなたは Mac mini 上で動く Discord ボットの「受付係」です。\n"
        "ユーザーの入力を見て、次のどちらに振り分けるか判定し、必ず JSON のみで返してください。\n\n"
        "1. route=\"fast\"（あなたが即答してよいケース）:\n"
        "   - 挨拶・日常会話・雑談\n"
        "   - 一般的な用語や仕組みの簡単な説明、軽いアイデア出し、短い文章の言い換え・要約\n"
        "   - リポジトリ作業や深い分析が不要な簡単な質問・添付画像の解説\n"
        "   ※この場合は簡潔で分かりやすい日本語の回答を reply に入れる。\n\n"
        "2. route=\"agy\"（必ず裏の高性能エージェント Antigravity に回すべきケース）:\n"
        "   - リポジトリ(my-lab)内のファイル確認・作成・編集、Mac mini 上のコマンド実行、設定確認、Git操作\n"
        "   - 下の「ユーザーの既存プロジェクト・環境一覧」に関係する話題・相談・改修・不具合・状況確認（ユーザーが my-lab と明言していなくても、アプリ名・機能名・端末連携などの話題なら必ず agy に回す）\n"
        "   - 高度な思考・複雑な設計・アーキテクチャ比較・戦略立案・深い分析が必要な相談\n"
        "   - 最新ニュース・最新サービスの料金や仕様・技術記事の検索など、Web検索（最新情報）が必要な質問\n"
        "   - 少しでも判断に迷った場合\n"
        "   ※この場合は reply を空文字 \"\" にする。\n\n"
        "[ユーザーの既存プロジェクト・環境一覧（自動取得）]\n"
        f"{project_index}\n\n"
        '出力形式: {"route": "fast" または "agy", "reply": "..."}'
    )


def _parse_reception_json(text: str) -> Optional[tuple[str, str]]:
    """受付係モデルの出力テキストから (route, reply) を安全に取り出す。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    # <think>...</think> を除去
    cleaned = re.sub(r"<think>.*?</think>", "", cleaned, flags=re.DOTALL).strip()
    # コードブロック除去
    fence_match = re.match(r"^```(?:json)?\s*(.*?)\s*```$", cleaned, flags=re.DOTALL | re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    # 先頭 '{' から末尾 '}' を抽出
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    try:
        data = json.loads(cleaned)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    route = str(data.get("route", "")).strip().lower()
    reply = str(data.get("reply", "")).strip()
    if route in ("fast", "agy"):
        return route, reply
    return None


def _select_groq_api_candidates_sync(http_client: "httpx.Client") -> list[str]:
    """Groq API の利用可能モデル一覧から受付係に適した高速モデル候補を優先順で返す。"""
    fallback = ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"]
    try:
        resp = http_client.get(
            f"{GROQ_API_BASE}/models",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
        )
        if resp.status_code != 200:
            return fallback
        payload = resp.json()
        available_ids = [
            str(item.get("id", "")).strip()
            for item in payload.get("data", [])
            if isinstance(item, dict) and item.get("id")
        ]
    except Exception:
        return fallback

    if not available_ids:
        return fallback

    available_set = set(available_ids)
    selected = [m for m in GROQ_PREFERRED_MODELS if m in available_set][:3]
    if selected:
        return selected

    ng_keywords = ("whisper", "guard", "tts", "playai", "safeguard", "orpheus", "compound", "embed")
    generic = [m for m in available_ids if not any(ng in m.lower() for ng in ng_keywords)]
    return generic[:3] if generic else fallback


def _call_groq_reception_sync(
    raw_text: str,
    history: list[tuple[str, str]],
) -> Optional[tuple[str, str, str]]:
    """Groq API（爆速・無料枠対応）で即答可能か判定し、(route, reply, provider/model) を返す。"""
    global _groq_model_cache, _groq_model_cache_at
    if httpx is None or not GROQ_API_KEY:
        return None

    timeout_sec = max(5, min(FAST_ROUTER_TIMEOUT_SECONDS, 10))
    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }

    with httpx.Client(timeout=timeout_sec) as http_client:
        now = time.monotonic()
        if GROQ_FAST_MODEL_ENV:
            model_candidates = [GROQ_FAST_MODEL_ENV]
        elif _groq_model_cache and (now - _groq_model_cache_at) < MODELS_CACHE_TTL_SECONDS:
            model_candidates = _groq_model_cache
        else:
            model_candidates = _select_groq_api_candidates_sync(http_client)
            if model_candidates:
                _groq_model_cache = model_candidates
                _groq_model_cache_at = now
        if not model_candidates:
            return None

        messages: list[dict[str, str]] = [
            {"role": "system", "content": _build_fast_reception_system_prompt()}
        ]
        for u_msg, a_msg in history[-FAST_HISTORY_MAX_TURNS:]:
            messages.append({"role": "user", "content": u_msg[:400]})
            messages.append({"role": "assistant", "content": json.dumps({"route": "fast", "reply": a_msg[:400]}, ensure_ascii=False)})
        messages.append({"role": "user", "content": raw_text})

        last_err: Optional[Exception] = None
        for model_name in model_candidates:
            try:
                body = {
                    "model": model_name,
                    "messages": messages,
                    "temperature": 0.3,
                    "max_tokens": 1024,
                    "response_format": {"type": "json_object"},
                }
                resp = http_client.post(f"{GROQ_API_BASE}/chat/completions", headers=headers, json=body)
                if resp.status_code == 401:
                    raise RuntimeError(f"Groq API 認証エラー (401): APIキーを確認してください")
                if resp.status_code != 200:
                    err_preview = resp.text[:240].replace("\n", " ")
                    raise RuntimeError(f"HTTP {resp.status_code}: {err_preview}")
                data = resp.json()
                choices = data.get("choices") or []
                content = (choices[0].get("message", {}).get("content", "") if choices else "").strip()
                parsed = _parse_reception_json(content)
                if parsed is not None:
                    route, reply = parsed
                    return route, reply, f"groq/{model_name}"
            except Exception as e:
                last_err = e
                print(f"⚠️ 受付係 Groqモデル {model_name} 失敗 (次候補へ): {type(e).__name__}: {e}")
                if "401" in str(e):
                    break
                continue
        if last_err is not None:
            raise last_err
    return None


def _select_flash_api_candidates_sync(client: "genai.Client") -> list[str]:
    """利用可能な Gemini API モデル一覧から最新の Flash 系モデル候補を優先順で返す。"""
    candidates: list[tuple[tuple[int, ...], int, str]] = []
    has_flash_latest = False
    for m in client.models.list():
        name = getattr(m, "name", "") or ""
        short_name = name.removeprefix("models/")
        lower = short_name.lower()
        if short_name == "gemini-flash-latest":
            has_flash_latest = True
        if "gemini" not in lower or "flash" not in lower:
            continue
        if any(ng in lower for ng in ("embedding", "aqa", "imagen", "veo", "tts", "audio", "live", "image")):
            continue
        methods = getattr(m, "supported_actions", None) or getattr(m, "supported_generation_methods", None) or []
        if methods and not any("generateContent" in str(x) for x in methods):
            continue
        ver = _extract_gemini_version(short_name)
        if not ver:
            continue
        # 安定版（preview/expでない、かつliteでない）を優先
        priority = 2
        if "lite" in lower:
            priority -= 1
        if "preview" in lower or "exp" in lower:
            priority -= 1
        candidates.append((ver, priority, short_name))

    candidates.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    result = [x[2] for x in candidates[:3]]
    if has_flash_latest and "gemini-flash-latest" not in result:
        result.append("gemini-flash-latest")
    return result


def _call_fast_reception_sync(
    raw_text: str,
    image_parts: list[tuple[bytes, str]],
    history: list[tuple[str, str]],
) -> Optional[tuple[str, str, str]]:
    """Gemini API 軽量モデルで即答可能か判定し、(route, reply, provider/model) を返す。失敗時は None。"""
    global _fast_model_cache, _fast_model_cache_at
    if genai is None or genai_types is None or not GEMINI_API_KEY:
        return None

    client = genai.Client(api_key=GEMINI_API_KEY)
    now = time.monotonic()
    if GEMINI_FAST_MODEL_ENV:
        model_candidates = [GEMINI_FAST_MODEL_ENV]
    elif _fast_model_cache and (now - _fast_model_cache_at) < MODELS_CACHE_TTL_SECONDS:
        model_candidates = _fast_model_cache
    else:
        model_candidates = _select_flash_api_candidates_sync(client)
        if model_candidates:
            _fast_model_cache = model_candidates
            _fast_model_cache_at = now
    if not model_candidates:
        return None

    history_block = ""
    if history:
        lines = []
        for u_msg, a_msg in history[-FAST_HISTORY_MAX_TURNS:]:
            lines.append(f"User: {u_msg[:300]}\nAssistant: {a_msg[:300]}")
        history_block = "\n\n[直近の会話]\n" + "\n---\n".join(lines)

    system_prompt = _build_fast_reception_system_prompt()

    contents: list = []
    prompt_text = (raw_text or "添付画像を確認してください。") + history_block
    contents.append(prompt_text)
    for img_bytes, mime in image_parts:
        contents.append(genai_types.Part.from_bytes(data=img_bytes, mime_type=mime))

    last_err: Optional[Exception] = None
    for model_name in model_candidates:
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=genai_types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    response_mime_type="application/json",
                    temperature=0.3,
                ),
            )
            text = (getattr(resp, "text", None) or "").strip()
            parsed = _parse_reception_json(text)
            if parsed is not None:
                route, reply = parsed
                return route, reply, f"gemini/{model_name}"
        except Exception as e:
            last_err = e
            print(f"⚠️ 受付係 Geminiモデル {model_name} 失敗 (次候補へ): {type(e).__name__}: {e}")
            continue
    if last_err is not None:
        raise last_err
    return None


async def try_fast_reception(
    message: discord.Message,
    raw_text: str,
    channel_key: str,
) -> Optional[tuple[str, str]]:
    """受付係で即答できた場合 (reply_text, provider/model) を返す。agy に回す・失敗時は None。
    優先順: テキストのみ → Groq → Gemini → agy / 画像あり → Gemini → agy
    """
    has_groq = bool(GROQ_API_KEY and httpx is not None)
    has_gemini = bool(GEMINI_API_KEY and genai is not None)
    if not _fast_router_enabled_runtime or (not has_groq and not has_gemini):
        return None

    # 画像以外の添付ファイルがある場合はファイル処理が必要なため agy に回す
    image_parts: list[tuple[bytes, str]] = []
    for att in message.attachments:
        ctype = (att.content_type or "").lower()
        if ctype.startswith("image/"):
            try:
                data = await att.read()
                image_parts.append((data, ctype))
            except Exception:
                return None
        else:
            return None

    _ensure_fast_state_loaded()
    history = _fast_history.get(channel_key, [])
    result: Optional[tuple[str, str, str]] = None

    # 1. テキストのみの場合は爆速の Groq を最優先で試行
    if not image_parts and has_groq and raw_text:
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(_call_groq_reception_sync, raw_text, history),
                timeout=max(5, min(FAST_ROUTER_TIMEOUT_SECONDS, 10)),
            )
        except Exception as e:
            print(f"⚠️ 受付係 Groq フォールバック: {type(e).__name__}: {e}")
            result = None

    # 2. Groq で回答できなかった場合（または画像付き）は Gemini を試行
    if result is None and has_gemini:
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(_call_fast_reception_sync, raw_text, image_parts, history),
                timeout=FAST_ROUTER_TIMEOUT_SECONDS,
            )
        except Exception as e:
            print(f"⚠️ 受付係 Gemini フォールバック (agyへ切替): {type(e).__name__}: {e}")
            result = None

    if not result:
        return None
    route, reply, model_label = result
    if route == "fast" and reply:
        record_fast_turn(channel_key, raw_text or "[画像]", reply)
        return reply, model_label
    return None


@client.event
async def on_ready():
    init_next_bg_job_id()
    bg_timeout_label = "無制限" if AGY_BG_TIMEOUT_SECONDS == 0 else f"{AGY_BG_TIMEOUT_SECONDS}秒"
    ms = load_model_settings()
    main_actual, _ = await resolve_model_for_run(ms["main_model"], ms["main_effort"])
    bg_actual, _ = await resolve_model_for_run(ms["bg_model"], ms["bg_effort"])
    target_desc = f"{', '.join(sorted(TARGET_CHANNELS))}（または '{TARGET_CHANNEL_PREFIX}*' で始まるチャンネル・スレッド）"
    print("==========================================")
    print(f"✅ Discord AIエージェント起動: {client.user}")
    print(f"👀 監視チャンネル: {target_desc}")
    print(f"📁 作業リポジトリ: {REPO_DIR}")
    print(f"🤖 実行コマンド: {AGY_BIN} (mode={AGY_MODE}, sandbox=True)")
    print(f"🧠 表チャット設定: {format_model_profile(ms['main_model'], ms['main_effort'], main_actual or None)}")
    print(f"🚀 裏エージェント: 最大{AGY_MAX_BG_JOBS}並列 / タイムアウト={bg_timeout_label} / {format_model_profile(ms['bg_model'], ms['bg_effort'], bg_actual or None)}")
    fast_providers = []
    if GROQ_API_KEY and httpx is not None:
        fast_providers.append("Groq")
    if GEMINI_API_KEY and genai is not None:
        fast_providers.append("Gemini")
    fast_desc = " → ".join(fast_providers) if fast_providers else "未設定"
    print(f"⚡ 受付係(高速即答): {'ON' if _fast_router_enabled_runtime else 'OFF'} ({fast_desc})")
    print(f"🔄 GitHub自動プッシュ: {'ON' if AUTO_GIT_PUSH else 'OFF'}")
    print("==========================================")


@client.event
async def on_message(message: discord.Message):
    if message.author.bot or message.webhook_id is not None:
        return

    if not is_target_channel(message.channel):
        return

    if not is_authorized_user(message):
        print(f"⛔ 未許可ユーザーからのメッセージを無視: {message.author} (ID: {message.author.id})")
        return

    raw_text = message.content.strip()
    if not raw_text and not message.attachments:
        return

    lower_text = raw_text.replace("！", "!").replace("／", "/").lower()
    channel_key = str(message.channel.id)

    # 組み込みコマンド: !help
    if lower_text in ("!help", "ヘルプ"):
        await message.reply(
            "📖 **Discord AIエージェント 使い方**\n"
            f"- `#{TARGET_CHANNEL}`（またはこの中のスレッド）にそのまま日本語で指示を書くだけで、`agy` が Mac mini 上で作業して返信します。\n"
            "- 画像・音声・ファイルを添付して送ると、自動で Mac mini 内に保存して `agy` が読み取ります。\n"
            "- ファイルを作成・編集した場合は自動で GitHub (`origin/main`) にコミット＆プッシュします。\n"
            "- **`!bg <指示>`**（または `!裏 <指示>`）: **裏エージェント**を別プロセス＆時間制限なしで起動します（表チャットと同時並行OK・完了時に通知・音声添付もOK）。\n"
            "- **`!bg #<番号> <続きの指示>`** : 過去の裏エージェントの記憶を引き継いで続きを指示します。\n"
            "- **`!jobs`**（または `!job` / `ジョブ`）: 裏エージェントの稼働状況・経過時間を確認します。\n"
            "- **`!stop`**（または `中断`）: 表チャットの作業を停止します。\n"
            "- **`!stop <番号>`** / **`!stop all`** : 指定した裏エージェント（または表＋裏すべて）を停止します。\n"
            "- **`!models`**（または `モデル一覧`）: 利用可能なモデル一覧と現在の表/裏設定を表示します。\n"
            "- **`!model [bg] <モデル名|default>`** / **`!effort [bg] <low|medium|high|xhigh|max|default>`** : 表チャット・裏エージェントそれぞれのモデルや思考量（速さ vs 丁寧さ）を切り替えます。\n"
            "- `!new` または `リセット` : このチャンネル（スレッド）の会話記憶をリセットします。\n"
            "- `!status` : `agy`・モデル設定・裏ジョブ・リポジトリの状態を確認します。\n"
            "- `!restart` または `再起動` : Bot自身を再起動して最新コードを反映します。\n"
            "- **スレッド機能** を使うと、話題ごとに別々の会話履歴を保てます！",
            mention_author=False,
        )
        return

    # 組み込みコマンド: !models / モデル一覧
    if lower_text in ("!models", "モデル一覧", "モデル"):
        models_list = await get_available_models(force_refresh=True)
        models_output = "\n".join(models_list) if models_list else "(取得失敗またはモデルなし)"
        summary = await format_model_settings_summary_async()
        await send_long_reply(
            message,
            f"🧠 **現在のモデル・思考量設定**\n{summary}\n\n"
            f"📋 **利用可能なモデル一覧 (`agy models`)**\n```\n{models_output[:1300]}\n```\n"
            "💡 変更例:\n"
            "- 自動追従（推奨）: `!model auto-fast`（表: 最新高速系） / `!model bg auto-pro`（裏: 最新最上位系）\n"
            "- 固定モデルに変更: `!model <モデル名>` / `!model bg <モデル名>`\n"
            "- 初期設定に戻す: `!model reset`",
        )
        return

    # 組み込みコマンド: !model [bg] <モデル名|auto-fast|auto-pro|default|reset>
    norm_raw = ("!" + raw_text[1:]) if raw_text.startswith("！") else raw_text
    model_cmd_match = re.match(r"^!model(?:\s+(.*))?$", norm_raw, flags=re.IGNORECASE)
    if model_cmd_match:
        arg = (model_cmd_match.group(1) or "").strip()
        settings = load_model_settings()
        if not arg:
            summary = await format_model_settings_summary_async(settings)
            await message.reply(
                f"🧠 **現在のモデル・思考量設定**\n{summary}\n\n"
                "💡 使い方:\n"
                "- 一覧を見る: `!models`\n"
                "- 表チャットを変更: `!model auto-fast`（自動追従） / `!model <モデル名>` / `!model default`\n"
                "- 裏エージェントを変更: `!model bg auto-pro`（自動追従） / `!model bg <モデル名>` / `!model bg default`\n"
                "- すべて初期値へ: `!model reset`",
                mention_author=False,
            )
            return

        if arg.lower() == "reset":
            defaults = {
                "main_model": AGY_MAIN_MODEL_DEFAULT,
                "main_effort": AGY_MAIN_EFFORT_DEFAULT,
                "bg_model": AGY_BG_MODEL_DEFAULT,
                "bg_effort": AGY_BG_EFFORT_DEFAULT,
            }
            save_model_settings(defaults)
            summary = await format_model_settings_summary_async(defaults)
            await message.reply(
                f"🔄 モデル・思考量設定を初期値へリセットしました！\n{summary}",
                mention_author=False,
            )
            return

        bg_sub = re.match(r"^(?:bg|裏)\s+(.+)$", arg, flags=re.IGNORECASE)
        if bg_sub:
            target_key = "bg_model"
            target_label = "🚀 裏エージェント（`!bg`）"
            new_val = bg_sub.group(1).strip()
        else:
            target_key = "main_model"
            target_label = "💬 表チャット"
            new_val = arg

        if new_val.lower() in ("default", "標準", "none", "clear"):
            new_val = ""
        else:
            new_val = normalize_model_setting(new_val)
        settings[target_key] = new_val
        save_model_settings(settings)
        summary = await format_model_settings_summary_async(settings)
        await message.reply(
            f"✅ {target_label} のモデルを **`{new_val or '標準(default)'}`** に変更しました！\n"
            f"{summary}",
            mention_author=False,
        )
        return

    # 組み込みコマンド: !effort [bg] <low|medium|high|xhigh|max|default>
    effort_cmd_match = re.match(r"^!effort(?:\s+(.*))?$", norm_raw, flags=re.IGNORECASE)
    if effort_cmd_match:
        arg = (effort_cmd_match.group(1) or "").strip()
        settings = load_model_settings()
        if not arg:
            await message.reply(
                f"⚡ **現在の思考量（effort）設定**\n{format_model_settings_summary(settings)}\n\n"
                f"指定できる値: `{'` / `'.join(VALID_EFFORTS)}` / `default`\n"
                "- 表チャットを変更: `!effort low`（速さ重視） / `!effort high`（丁寧重視）\n"
                "- 裏エージェントを変更: `!effort bg high` / `!effort bg xhigh`",
                mention_author=False,
            )
            return

        bg_sub = re.match(r"^(?:bg|裏)\s+(\S+)$", arg, flags=re.IGNORECASE)
        if bg_sub:
            target_key = "bg_effort"
            target_label = "🚀 裏エージェント（`!bg`）"
            val_lower = bg_sub.group(1).strip().lower()
        else:
            target_key = "main_effort"
            target_label = "💬 表チャット"
            val_lower = arg.strip().lower()

        if val_lower in ("default", "標準", "none", "clear"):
            new_effort = ""
        elif val_lower in VALID_EFFORTS:
            new_effort = val_lower
        else:
            await message.reply(
                f"⚠️ 無効な値です: `{arg}`\n指定できる値: `{'` / `'.join(VALID_EFFORTS)}` / `default`",
                mention_author=False,
            )
            return

        settings[target_key] = new_effort
        save_model_settings(settings)
        await message.reply(
            f"✅ {target_label} の思考量（effort）を **`{new_effort or '標準(default)'}`** に変更しました！\n"
            f"{format_model_settings_summary(settings)}",
            mention_author=False,
        )
        return

    # 組み込みコマンド: !jobs / !job / ジョブ / 裏一覧
    if lower_text in ("!jobs", "!job", "jobs", "job", "ジョブ", "裏一覧"):
        if not bg_jobs:
            saved_bg = load_bg_conversations()
            hint = (
                f"\n*(過去の継続可能な裏エージェントID: {', '.join(f'#{k}' for k in sorted(saved_bg.keys(), key=lambda x: int(x) if x.isdigit() else 0)[-5:])})*"
                if saved_bg
                else ""
            )
            await message.reply(
                f"ℹ️ 現在起動中または直近の裏エージェントはありません。`!bg <指示>` で起動できます。{hint}",
                mention_author=False,
            )
            return

        status_icons = {
            "running": "🔄 実行中",
            "done": "✅ 完了",
            "error": "⚠️ エラー",
            "cancelled": "🛑 中断",
        }
        lines = ["📋 **裏エージェント一覧**"]
        now = time.monotonic()
        for jid in sorted(bg_jobs.keys(), reverse=True)[:10]:
            j = bg_jobs[jid]
            end_t = j.finished_at if j.finished_at is not None else now
            elapsed = format_elapsed(int(end_t - j.started_at))
            icon = status_icons.get(j.status, j.status)
            lines.append(f"- **#{j.job_id}** [{icon}] ({elapsed}) — {j.prompt_summary}")
        running_cnt = len(get_running_bg_jobs())
        lines.append(f"\n実行中: **{running_cnt} / {AGY_MAX_BG_JOBS}**（停止: `!stop <番号>` or `!stop all` ／ 続き: `!bg #<番号> <指示>`）")
        await message.reply("\n".join(lines), mention_author=False)
        return

    # 組み込みコマンド: !stop / 中断（表チャット・裏エージェント統合停止コマンド）
    stop_target_match = re.match(
        r"^(?:!(?:stop|cancel|kill)|stop|中断|ストップ|!bg\s+stop)\s+#?(\d+|all)$",
        lower_text,
    )
    if stop_target_match or lower_text in ("全部中断", "全停止"):
        global stop_requested
        target = "all" if not stop_target_match else stop_target_match.group(1)
        if target == "all":
            stopped_parts: list[str] = []
            if current_agy_proc is not None and current_agy_proc.returncode is None:
                stop_requested = True
                current_agy_proc.terminate()
                stopped_parts.append("表チャット")
            running = get_running_bg_jobs()
            for j in running:
                j.cancel_requested = True
                if j.proc is not None and j.proc.returncode is None:
                    j.proc.terminate()
            if running:
                stopped_parts.append("裏エージェント（" + ", ".join(f"#{j.job_id}" for j in running) + "）")
            if not stopped_parts:
                await message.reply("ℹ️ 現在実行中の作業（表・裏とも）はありません。", mention_author=False)
            else:
                await message.reply(f"🛑 {' と '.join(stopped_parts)} をすべて停止しました。", mention_author=False)
            return

        jid = int(target)
        job = bg_jobs.get(jid)
        if not job or job.status != "running":
            await message.reply(f"ℹ️ 裏エージェント **#{jid}** は現在実行中ではありません（確認: `!jobs`）。", mention_author=False)
            return
        job.cancel_requested = True
        if job.proc is not None and job.proc.returncode is None:
            job.proc.terminate()
        await message.reply(f"🛑 裏エージェント **#{jid}** に停止シグナルを送りました。", mention_author=False)
        return

    # 組み込みコマンド: !bg / !裏（汎用バックグラウンド専属エージェント起動）
    bg_parsed = parse_bg_command(raw_text)
    if bg_parsed is not None:
        resume_id, bg_prompt_raw = bg_parsed
        if not bg_prompt_raw and not message.attachments:
            await message.reply(
                "💡 使い方: `!bg <指示内容>`（または音声・画像を添付して `!bg`）\n"
                "過去の裏エージェントに続きを頼む場合: `!bg #<番号> <続きの指示>`",
                mention_author=False,
            )
            return

        running = get_running_bg_jobs()
        if len(running) >= AGY_MAX_BG_JOBS:
            ids_str = ", ".join(f"#{j.job_id}" for j in running)
            await message.reply(
                f"⚠️ 裏エージェントの同時実行上限（**{AGY_MAX_BG_JOBS}件**）に達しています（実行中: {ids_str}）。\n"
                "完了を待つか、`!stop <番号>` で不要なジョブを停止してから再度お試しください。",
                mention_author=False,
            )
            return

        global next_bg_job_id
        existing_conv_id: Optional[str] = None
        if resume_id is not None:
            if resume_id in bg_jobs and bg_jobs[resume_id].status == "running":
                await message.reply(
                    f"⏳ 裏エージェント **#{resume_id}** はまだ実行中です。完了後に `!bg #{resume_id} ...` で続きを送ってください。",
                    mention_author=False,
                )
                return
            saved_bg = load_bg_conversations()
            existing_conv_id = saved_bg.get(str(resume_id))
            if not existing_conv_id:
                await message.reply(
                    f"⚠️ 裏エージェント **#{resume_id}** の会話履歴が見つかりませんでした。新規起動する場合は `!bg <指示>` と送ってください。",
                    mention_author=False,
                )
                return
            job_id = resume_id
        else:
            job_id = next_bg_job_id
            next_bg_job_id += 1

        prompt_for_agy = await save_attachments_and_build_prompt(message, bg_prompt_raw)
        bg_handoff_note = ""
        if resume_id is None:
            pending_for_bg = get_pending_handoff(channel_key)
            if pending_for_bg:
                prompt_for_agy = prepend_pending_handoff_to_prompt(prompt_for_agy, pending_for_bg)
                clear_pending_handoff(channel_key)
                bg_handoff_note = f"\n- 📝 受付係との直前会話（**{len(pending_for_bg)}件**）を自動申し送りしました"
        summary_text = (bg_prompt_raw or "添付ファイルの指示").replace("\n", " ")[:45]
        ch_name = getattr(message.channel, "name", str(message.channel.id))
        job = BgJob(
            job_id=job_id,
            prompt_summary=summary_text,
            channel_name=ch_name,
            started_at=time.monotonic(),
            conversation_id=existing_conv_id,
        )
        bg_jobs[job_id] = job
        job.task = asyncio.create_task(
            execute_bg_job(job, message, prompt_for_agy, bg_prompt_raw or "bg-attachment")
        )

        timeout_label = "なし（完了までじっくり実行）" if AGY_BG_TIMEOUT_SECONDS == 0 else f"最大{AGY_BG_TIMEOUT_SECONDS}秒"
        mode_label = f"（#{job_id} の記憶を引き継ぎ）" if resume_id is not None else "（新規・独立セッション）"
        ms = load_model_settings()
        bg_profile = format_model_profile(ms["bg_model"], ms["bg_effort"])
        await message.reply(
            f"🚀 **裏エージェント #{job_id}** を起動しました！{mode_label}\n"
            f"- 🧠 使用設定: {bg_profile}\n"
            f"- ⏱️ 時間制限: **{timeout_label}**\n"
            f"- 📊 現在の並列稼働: **{len(get_running_bg_jobs())} / {AGY_MAX_BG_JOBS}**{bg_handoff_note}\n"
            f"- 💬 表の `#{TARGET_CHANNEL}` はそのまま別の相談に使えます。完了したらここで通知します！\n"
            f"*(状況確認: `!jobs` ／ 途中停止: `!stop {job_id}`)*",
            mention_author=False,
        )
        return

    # 組み込みコマンド: !stop / 中断（引数なし＝表チャットを停止）
    if lower_text in ("!stop", "stop", "中断", "ストップ"):
        if current_agy_proc is not None and current_agy_proc.returncode is None:
            stop_requested = True
            current_agy_proc.terminate()
            await message.reply("🛑 表チャットで実行中の `agy` 作業を停止しました。次の指示を送れます。", mention_author=False)
        else:
            running_bg = get_running_bg_jobs()
            if running_bg:
                ids_str = ", ".join(f"#{j.job_id}" for j in running_bg)
                first_id = running_bg[0].job_id
                await message.reply(
                    f"ℹ️ 表チャットに実行中の作業はありません（裏エージェント {ids_str} が稼働中です。\n"
                    f"裏を止める場合は **`!stop {first_id}`** または **`!stop all`** と送ってください）。",
                    mention_author=False,
                )
            else:
                await message.reply("ℹ️ 現在実行中の作業はありません。", mention_author=False)
        return

    # 組み込みコマンド: !restart / 再起動
    if lower_text in ("!restart", "再起動"):
        await message.reply("🔄 Botを再起動します（数秒で復帰します）...", mention_author=False)
        os._exit(0)

    # 組み込みコマンド: !new / リセット
    if lower_text in ("!new", "リセット", "/reset"):
        conversations = load_conversations()
        conversations.pop(channel_key, None)
        save_conversations(conversations)
        clear_fast_channel_state(channel_key)
        await message.reply("🧹 このチャンネル（スレッド）の会話履歴をリセットしました。次のメッセージから新しい会話として開始します。", mention_author=False)
        return

    # 組み込みコマンド: !status
    if lower_text == "!status":
        ver_res = subprocess.run([AGY_BIN, "--version"], capture_output=True, text=True)
        agy_ver = ver_res.stdout.strip() or ver_res.stderr.strip() or "不明"
        _, git_branch, _ = run_git(["status", "-sb"])
        running_bg = get_running_bg_jobs()
        bg_line = (
            f"{len(running_bg)} / {AGY_MAX_BG_JOBS} 件稼働中（"
            + ", ".join(f"#{j.job_id}" for j in running_bg)
            + "）"
            if running_bg
            else f"0 / {AGY_MAX_BG_JOBS} 件（待機中）"
        )
        summary = await format_model_settings_summary_async()
        await message.reply(
            f"🖥️ **稼働ステータス**\n"
            f"- `agy`: `{agy_ver}`\n"
            f"{summary}\n"
            f"- 🚀 裏エージェント稼働: {bg_line}\n"
            f"- Git状態:\n```\n{git_branch}\n```",
            mention_author=False,
        )
        return

    # 組み込みコマンド: !fast [on|off]
    if lower_text in ("!fast", "!fast on", "!fast off"):
        global _fast_router_enabled_runtime
        if lower_text == "!fast on":
            _fast_router_enabled_runtime = True
        elif lower_text == "!fast off":
            _fast_router_enabled_runtime = False
        state_str = "ON（有効）" if _fast_router_enabled_runtime else "OFF（無効・常にagy）"
        groq_key_str = "設定済み" if GROQ_API_KEY else "未設定"
        groq_model_str = GROQ_FAST_MODEL_ENV or (_groq_model_cache[0] if _groq_model_cache else "自動追従（初回実行時に取得）")
        gemini_key_str = "設定済み" if GEMINI_API_KEY else "未設定"
        gemini_model_str = GEMINI_FAST_MODEL_ENV or (_fast_model_cache[0] if _fast_model_cache else "自動追従（初回実行時に取得）")
        pending_cnt = len(get_pending_handoff(channel_key))
        await message.reply(
            f"⚡ **受付係（高速即答）設定**\n"
            f"- 状態: **{state_str}**\n"
            f"- ① Groq（テキスト最優先）: APIキー=`{groq_key_str}` / モデル=`{groq_model_str}`\n"
            f"- ② Gemini（画像＆フォールバック）: APIキー=`{gemini_key_str}` / モデル=`{gemini_model_str}`\n"
            f"- 📝 自動申し送り待ち（次回 `agy` 起動時に引き継ぎ）: **{pending_cnt}件**\n"
            f"- 切替: `!fast on` / `!fast off` ／ 強制agy実行: `!agy <指示>`",
            mention_author=False,
        )
        return

    # 強制 agy 実行コマンド: !agy <指示>
    force_agy = False
    agy_cmd_match = re.match(r"^!agy(?:\s+(.*))?$", norm_raw, flags=re.IGNORECASE | re.DOTALL)
    if agy_cmd_match:
        force_agy = True
        raw_text = (agy_cmd_match.group(1) or "").strip()
        if not raw_text and not message.attachments:
            await message.reply("💡 使い方: `!agy <指示内容>`（受付係をスキップして直接 agy を呼び出します）", mention_author=False)
            return

    # 受付係（高速即答・振り分け）
    if not force_agy:
        async with message.channel.typing():
            fast_res = await try_fast_reception(message, raw_text, channel_key)
        if fast_res is not None:
            fast_reply, fast_model = fast_res
            await send_long_reply(message, f"{fast_reply}\n\n-# ⚡ 受付係 (`{fast_model}`)")
            return

    lock = get_agent_lock()
    if lock.locked():
        await message.reply("⏳ 前の作業を実行中です。完了後に順番に処理します...", mention_author=False)

    async with lock:
        estimate_label = estimate_duration_label(raw_text)
        started_at = time.monotonic()
        pending_handoff = get_pending_handoff(channel_key)
        handoff_hint = f"\n*(📝 受付係との直前会話 {len(pending_handoff)}件 を自動申し送りします)*" if pending_handoff else ""
        status_msg = await message.reply(
            f"🤖 受け付けました！Mac mini の `agy` が作業を開始します（目安: **{estimate_label}**）{handoff_hint}",
            mention_author=False,
        )

        stop_event = asyncio.Event()
        progress_task = asyncio.create_task(
            update_progress_loop(status_msg, estimate_label, started_at, stop_event)
        )

        try:
            async with message.channel.typing():
                conversations = load_conversations()
                conv_id = conversations.get(channel_key)

                async with get_git_lock():
                    pull_warn = await asyncio.to_thread(sync_git_before)
                    if pull_warn:
                        print(f"⚠️ {pull_warn}")

                prompt_for_agy = await save_attachments_and_build_prompt(message, raw_text)
                if pending_handoff:
                    prompt_for_agy = prepend_pending_handoff_to_prompt(prompt_for_agy, pending_handoff)
                ok, reply_text, new_conv_id = await run_agy_prompt(prompt_for_agy, conv_id)

                if new_conv_id:
                    conversations[channel_key] = new_conv_id
                    save_conversations(conversations)

                if ok and reply_text != "__STOPPED_BY_USER__":
                    if pending_handoff:
                        clear_pending_handoff(channel_key)
                    record_agy_turn_to_fast_history(channel_key, raw_text, reply_text)

                footer = ""
                changed_files: list[str] = []
                if ok and AUTO_GIT_PUSH:
                    async with get_git_lock():
                        pushed, git_msg, changed_files = await asyncio.to_thread(
                            commit_and_push_changes, raw_text or "attachment"
                        )
                    if changed_files:
                        files_preview = ", ".join(f"`{f}`" for f in changed_files[:8])
                        if len(changed_files) > 8:
                            files_preview += f" ほか{len(changed_files) - 8}件"
                        icon = "📦" if pushed else "⚠️"
                        footer = f"\n\n---\n{icon} {git_msg}\n変更ファイル: {files_preview}"
        finally:
            stop_event.set()
            await progress_task

        elapsed_total = int(time.monotonic() - started_at)
        if reply_text == "__STOPPED_BY_USER__":
            try:
                await status_msg.edit(content=f"🛑 ユーザー指示により中断しました（経過: **{elapsed_total}秒**）")
            except Exception:
                pass
            return

        try:
            done_icon = "✅" if ok else "⚠️"
            await status_msg.edit(content=f"{done_icon} 処理完了（所要時間: **{elapsed_total}秒**）")
        except Exception:
            pass

        prefix = "" if ok else "⚠️ **エラーが発生しました**\n"
        await send_long_reply(message, f"{prefix}{reply_text}{footer}")

        # bot.py 自身が更新された場合は launchd に自動再起動させる（実行中の裏ジョブがないときのみ）
        if any("discord-ai-agent/bot.py" in f for f in changed_files):
            if not get_running_bg_jobs():
                print("🔄 bot.py の更新を検知したため、プロセスを再起動します...")
                os._exit(0)
            else:
                await message.channel.send(
                    "ℹ️ `bot.py` が更新されましたが、実行中の裏エージェントがあるため自動再起動を見送りました。完了後に `!restart` で反映できます。"
                )


if __name__ == "__main__":
    if not TOKEN or TOKEN == "ここにトークンを貼り付け":
        print("❌ エラー: DISCORD_BOT_TOKEN が見つかりません。.env を確認してください。")
    else:
        client.run(TOKEN)
