import os
import io
import time
import uuid
import hmac
import hashlib
import secrets
import shutil
import threading
import atexit
from concurrent.futures import ThreadPoolExecutor

import chess
import chess.pgn
import chess.engine
from flask import Flask, jsonify, render_template, request
from flask_socketio import SocketIO, join_room, emit

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "change-me-before-production")
socketio = SocketIO(
    app,
    cors_allowed_origins=os.environ.get("CORS_ORIGINS", "*"),
    async_mode="threading",
    max_http_buffer_size=2_000_000,
)

ENGINE_PATH = os.environ.get("STOCKFISH_PATH", "/usr/games/stockfish")


def _read_cpu_count():
    try:
        count = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        count = os.cpu_count() or 1
    try:
        with open("/sys/fs/cgroup/cpu.max", "r", encoding="ascii") as f:
            quota, period = f.read().strip().split()[:2]
        if quota != "max":
            count = min(count, max(1, int(int(quota) / int(period))))
    except (OSError, ValueError, ZeroDivisionError):
        pass
    return max(1, min(64, count))


def _read_memory_mb():
    candidates = []
    try:
        with open("/sys/fs/cgroup/memory.max", "r", encoding="ascii") as f:
            value = f.read().strip()
        if value != "max":
            candidates.append(int(value) // (1024 * 1024))
    except (OSError, ValueError):
        pass
    try:
        with open("/sys/fs/cgroup/memory/memory.limit_in_bytes", "r", encoding="ascii") as f:
            value = int(f.read().strip())
        if value < (1 << 60):
            candidates.append(value // (1024 * 1024))
    except (OSError, ValueError):
        pass
    try:
        with open("/proc/meminfo", "r", encoding="ascii") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    candidates.append(int(line.split()[1]) // 1024)
                    break
    except (OSError, ValueError, IndexError):
        pass
    positive = [v for v in candidates if v > 0]
    return min(positive) if positive else 4096


CPU_COUNT = _read_cpu_count()
TOTAL_MEMORY_MB = _read_memory_mb()


def _env_int(name, default):
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


_requested_threads = _env_int("MAX_THREADS", 0)
THREADS = CPU_COUNT if _requested_threads <= 0 else min(CPU_COUNT, max(1, _requested_threads))
_requested_hash = _env_int("MAX_HASH_MB", 0)
_auto_hash = max(64, min(16384, int(TOTAL_MEMORY_MB * 0.50)))
HASH_MB = _auto_hash if _requested_hash <= 0 else min(
    max(64, _requested_hash), max(64, int(TOTAL_MEMORY_MB * 0.70)), 32768
)

DEFAULT_MOVE_SECONDS = min(300.0, max(1.0, float(os.environ.get("STOCKFISH_MOVE_SECONDS", "30"))))
SYZYGY_PATH = os.environ.get("SYZYGY_PATH", "").strip()

_engine = None
_engine_lock = threading.Lock()
_cloud_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="deep-analysis")
_cloud_jobs = {}
_cloud_lock = threading.Lock()

_battles = {}
_battles_lock = threading.Lock()
MAX_ACTIVE_BATTLES = max(1, min(500, _env_int("MAX_ACTIVE_BATTLES", 100)))
BATTLE_TTL_SECONDS = 7 * 24 * 60 * 60

_rooms = {}
_rooms_lock = threading.Lock()


def get_engine():
    """Create one persistent Stockfish process and use the best safe host settings."""
    global _engine
    if _engine is not None:
        return _engine

    executable = ENGINE_PATH
    if not (os.path.isfile(executable) and os.access(executable, os.X_OK)):
        executable = shutil.which(ENGINE_PATH) or ""
    if not executable:
        raise RuntimeError(
            f"Stockfish executable not found or not executable: {ENGINE_PATH}. "
            "Install the official Stockfish binary and set STOCKFISH_PATH."
        )

    eng = chess.engine.SimpleEngine.popen_uci(executable)
    options = eng.options
    config = {}

    if "Threads" in options:
        config["Threads"] = THREADS
    if "Hash" in options:
        config["Hash"] = HASH_MB
    if "MultiPV" in options:
        config["MultiPV"] = 1
    if "Ponder" in options:
        config["Ponder"] = False
    if "Skill Level" in options:
        config["Skill Level"] = 20
    if "UCI_LimitStrength" in options:
        config["UCI_LimitStrength"] = False
    if "UCI_ShowWDL" in options:
        config["UCI_ShowWDL"] = True
    if "Move Overhead" in options:
        config["Move Overhead"] = 50
    if SYZYGY_PATH and os.path.isdir(SYZYGY_PATH) and "SyzygyPath" in options:
        config["SyzygyPath"] = SYZYGY_PATH
        if "SyzygyProbeLimit" in options:
            config["SyzygyProbeLimit"] = 7
    if "NumaPolicy" in options:
        config["NumaPolicy"] = "auto"

    if config:
        eng.configure(config)
    _engine = eng
    return _engine


def close_engine():
    global _engine
    if _engine is not None:
        try:
            _engine.quit()
        except Exception:
            pass
        _engine = None


atexit.register(close_engine)


def parse_board(fen=None):
    board = chess.Board(fen) if fen else chess.Board()
    if not board.is_valid():
        raise ValueError("Invalid chess position/FEN.")
    return board


def _engine_best_move(board, seconds, info_flags=True):
    """Call Stockfish with full-strength settings; no Elo/skill handicap."""
    seconds = min(300.0, max(0.1, float(seconds)))
    info_mask = (
        chess.engine.INFO_BASIC | chess.engine.INFO_SCORE | chess.engine.INFO_PV
    ) if info_flags else chess.engine.INFO_NONE

    with _engine_lock:
        eng = get_engine()
        result = eng.play(board, chess.engine.Limit(time=seconds), info=info_mask)
        if result.move is None:
            raise RuntimeError("Stockfish returned no move.")
        info = result.info or {}
        score = info.get("score")
        pov_score = score.pov(board.turn) if score else None
        return result.move, {
            "depth": info.get("depth"),
            "nodes": info.get("nodes"),
            "nps": info.get("nps"),
            "time": info.get("time"),
            "score_cp": pov_score.score(mate_score=100000) if pov_score else None,
            "mate": pov_score.mate() if pov_score else None,
        }


def _game_over(board):
    return board.is_game_over(claim_draw=True)


def _make_pgn(board, headers=None, result=None):
    game = chess.pgn.Game()
    game.setup(board.root())
    node = game
    for move in board.move_stack:
        node = node.add_variation(move)
    if headers:
        for key, value in headers.items():
            if key not in ("FEN", "SetUp"):
                game.headers[key] = str(value)
    game.headers["Result"] = result or (board.result(claim_draw=True) if _game_over(board) else "*")
    return str(game)


def _purge_battles():
    cutoff = time.time() - BATTLE_TTL_SECONDS
    with _battles_lock:
        expired = [
            bid for bid, item in _battles.items()
            if item.get("updated_at", item["created_at"]) < cutoff
        ]
        for bid in expired:
            _battles.pop(bid, None)


def _battle_token_ok(match, supplied):
    digest = hashlib.sha256((supplied or "").encode("utf-8")).hexdigest()
    return hmac.compare_digest(match["token_hash"], digest)


def _battle_snapshot(match, include_legal=True):
    board = match["board"]
    status = match["status"]
    is_external_turn = board.turn == match["external_color"]
    legal = [m.uci() for m in board.legal_moves] if include_legal and status == "active" and is_external_turn else []
    return {
        "battle_id": match["id"],
        "status": status,
        "fen": board.fen(),
        "turn": "white" if board.turn == chess.WHITE else "black",
        "external_color": "white" if match["external_color"] == chess.WHITE else "black",
        "strongchess_color": "white" if match["strongchess_color"] == chess.WHITE else "black",
        "external_to_move": is_external_turn and status == "active",
        "legal_moves_uci": legal,
        "ply": board.ply(),
        "max_plies": match["max_plies"],
        "result": match.get("result"),
        "termination": match.get("termination"),
        "think_seconds": match["think_seconds"],
        "moves": list(match["moves"]),
        "pgn": _make_pgn(board, {"White": "StrongChess" if match["strongchess_color"] else "ExternalBot",
                                 "Black": "StrongChess" if not match["strongchess_color"] else "ExternalBot"},
                         match.get("result")),
    }


def _finish_match(match, termination=None):
    board = match["board"]
    if _game_over(board):
        match["status"] = "finished"
        match["result"] = board.result(claim_draw=True)
        match["termination"] = termination or board.outcome(claim_draw=True).termination.name
    elif board.ply() >= match["max_plies"]:
        match["status"] = "finished"
        match["result"] = "1/2-1/2"
        match["termination"] = "ply_limit"
    match["updated_at"] = time.time()


def _strongchess_move(match):
    board = match["board"]
    if match["status"] != "active" or board.turn != match["strongchess_color"]:
        return
    move, info = _engine_best_move(board, match["think_seconds"])
    san = board.san(move)
    color = "white" if board.turn == chess.WHITE else "black"
    board.push(move)
    match["moves"].append({
        "ply": board.ply(), "color": color, "source": "strongchess",
        "uci": move.uci(), "san": san, **info
    })
    _finish_match(match)
    match["updated_at"] = time.time()


def _check_arena_creation_auth():
    required = os.environ.get("ARENA_CREATE_KEY", "").strip()
    if not required:
        return True
    supplied = request.headers.get("X-Arena-Key", "")
    return hmac.compare_digest(required, supplied)


@app.get("/")
def index():
    return render_template(
        "index.html",
        threads=THREADS,
        hash_mb=HASH_MB,
        cpu_count=CPU_COUNT,
        memory_mb=TOTAL_MEMORY_MB,
        default_seconds=int(DEFAULT_MOVE_SECONDS),
    )


@app.get("/api/health")
def health():
    return jsonify({
        "ok": True,
        "engine_path_configured": bool(ENGINE_PATH),
        "threads": THREADS,
        "hash_mb": HASH_MB,
        "detected_cpus": CPU_COUNT,
        "detected_memory_mb": TOTAL_MEMORY_MB,
        "default_move_seconds": DEFAULT_MOVE_SECONDS,
    })


@app.post("/api/move")
def best_move():
    data = request.get_json(silent=True) or {}
    try:
        board = parse_board(data.get("fen"))
        if _game_over(board):
            return jsonify(error="Game is over."), 400
        seconds = float(data.get("seconds", DEFAULT_MOVE_SECONDS))
        move, info = _engine_best_move(board, seconds)
        return jsonify(uci=move.uci(), san=board.san(move), **info)
    except (ValueError, TypeError) as exc:
        return jsonify(error=str(exc)), 400
    except Exception as exc:
        app.logger.exception("Stockfish move failed")
        return jsonify(error=f"Engine error: {exc}"), 500


@app.post("/api/analyze")
def analyze():
    data = request.get_json(silent=True) or {}
    try:
        board = parse_board(data.get("fen"))
        seconds = min(120.0, max(0.2, float(data.get("seconds", 10))))
        multipv = min(5, max(1, int(data.get("multipv", 3))))
        with _engine_lock:
            eng = get_engine()
            infos = eng.analyse(
                board,
                chess.engine.Limit(time=seconds),
                multipv=multipv,
            )
        if isinstance(infos, dict):
            infos = [infos]
        lines = []
        for info in infos:
            pv = info.get("pv", [])
            score = info.get("score")
            pov = score.pov(board.turn) if score else None
            lines.append({
                "depth": info.get("depth"),
                "nodes": info.get("nodes"),
                "nps": info.get("nps"),
                "score_cp": pov.score(mate_score=100000) if pov else None,
                "mate": pov.mate() if pov else None,
                "bestmove": board.san(pv[0]) if pv else None,
                "pv": board.variation_san(pv) if pv else "",
            })
        return jsonify(lines=lines)
    except (ValueError, TypeError) as exc:
        return jsonify(error=str(exc)), 400
    except Exception as exc:
        app.logger.exception("Analysis failed")
        return jsonify(error=f"Analysis error: {exc}"), 500


@app.post("/api/pgn")
def pgn_upload():
    if "file" not in request.files:
        return jsonify(error="Choose a PGN file."), 400
    raw = request.files["file"].read(1_000_001)
    if len(raw) > 1_000_000:
        return jsonify(error="PGN file too large (1 MB max)."), 413
    try:
        game = chess.pgn.read_game(io.StringIO(raw.decode("utf-8-sig")))
        if game is None:
            raise ValueError("No game found in PGN.")
        board = game.board()
        moves = []
        for move in game.mainline_moves():
            moves.append({"san": board.san(move), "uci": move.uci()})
            board.push(move)
        return jsonify(
            headers=dict(game.headers),
            moves=moves,
            final_fen=board.fen(),
            pgn=str(game),
        )
    except Exception as exc:
        return jsonify(error=f"Could not parse PGN: {exc}"), 400


def _run_cloud(job_id, fen, seconds, multipv):
    try:
        board = parse_board(fen)
        with _engine_lock:
            eng = get_engine()
            infos = eng.analyse(board, chess.engine.Limit(time=seconds), multipv=multipv)
        if isinstance(infos, dict):
            infos = [infos]
        results = []
        for info in infos:
            pv = info.get("pv", [])
            score = info.get("score")
            pov = score.pov(board.turn) if score else None
            results.append({
                "depth": info.get("depth"),
                "score_cp": pov.score(mate_score=100000) if pov else None,
                "mate": pov.mate() if pov else None,
                "bestmove": board.san(pv[0]) if pv else None,
                "pv": board.variation_san(pv) if pv else "",
                "nodes": info.get("nodes"),
            })
        with _cloud_lock:
            _cloud_jobs[job_id] = {"status": "done", "result": results, "finished_at": time.time()}
    except Exception as exc:
        with _cloud_lock:
            _cloud_jobs[job_id] = {"status": "error", "error": str(exc), "finished_at": time.time()}


@app.post("/api/cloud")
def cloud_start():
    data = request.get_json(silent=True) or {}
    try:
        board = parse_board(data.get("fen"))
        seconds = min(1800, max(5, int(data.get("seconds", 120))))
        multipv = min(5, max(1, int(data.get("multipv", 3))))
        job_id = uuid.uuid4().hex
        with _cloud_lock:
            if len(_cloud_jobs) > 200:
                for key in list(_cloud_jobs)[:100]:
                    _cloud_jobs.pop(key, None)
            _cloud_jobs[job_id] = {"status": "running", "created_at": time.time()}
        _cloud_pool.submit(_run_cloud, job_id, board.fen(), seconds, multipv)
        return jsonify(job_id=job_id, status="running")
    except (ValueError, TypeError) as exc:
        return jsonify(error=str(exc)), 400


@app.get("/api/cloud/<job_id>")
def cloud_status(job_id):
    with _cloud_lock:
        item = _cloud_jobs.get(job_id)
    if not item:
        return jsonify(error="Job not found or expired."), 404
    return jsonify(item)


# ----------------------------- Bot Arena API -----------------------------

@app.post("/api/battles")
def create_battle():
    if not _check_arena_creation_auth():
        return jsonify(error="Missing or invalid X-Arena-Key."), 401

    _purge_battles()
    data = request.get_json(silent=True) or {}
    try:
        external_color_name = str(data.get("external_color", "black")).lower()
        if external_color_name not in ("white", "black"):
            raise ValueError("external_color must be 'white' or 'black'.")
        external_color = chess.WHITE if external_color_name == "white" else chess.BLACK
        think_seconds = min(300.0, max(0.1, float(data.get("think_seconds", DEFAULT_MOVE_SECONDS))))
        max_plies = min(512, max(20, int(data.get("max_plies", 300))))
        board = parse_board(data.get("fen"))
    except (ValueError, TypeError) as exc:
        return jsonify(error=str(exc)), 400

    with _battles_lock:
        active_count = sum(1 for m in _battles.values() if m["status"] == "active")
        if active_count >= MAX_ACTIVE_BATTLES:
            return jsonify(error="Battle capacity reached. Try again later."), 429
        battle_id = uuid.uuid4().hex[:16]
        token = secrets.token_urlsafe(32)
        strongchess_color = not external_color
        match = {
            "id": battle_id,
            "token_hash": hashlib.sha256(token.encode("utf-8")).hexdigest(),
            "board": board,
            "external_color": external_color,
            "strongchess_color": strongchess_color,
            "think_seconds": think_seconds,
            "max_plies": max_plies,
            "moves": [],
            "status": "active",
            "result": None,
            "termination": None,
            "created_at": time.time(),
            "updated_at": time.time(),
            "lock": threading.RLock(),
        }
        _battles[battle_id] = match

    try:
        with match["lock"]:
            _finish_match(match)
            if match["status"] == "active" and board.turn == strongchess_color:
                _strongchess_move(match)
            snapshot = _battle_snapshot(match)
        snapshot.update({
            "api_token": token,
            "api_base": request.host_url.rstrip("/"),
            "opponent": "StrongChess / Stockfish",
            "stockfish_think_seconds": think_seconds,
        })
        return jsonify(snapshot), 201
    except Exception as exc:
        app.logger.exception("Could not start battle")
        with _battles_lock:
            _battles.pop(battle_id, None)
        return jsonify(error=f"Could not start Stockfish battle: {exc}"), 500


def _get_battle_or_404(battle_id):
    with _battles_lock:
        return _battles.get(battle_id)


def _authorize_battle(match):
    auth = request.headers.get("Authorization", "")
    supplied = auth[7:].strip() if auth.lower().startswith("bearer ") else request.headers.get("X-Battle-Token", "")
    return _battle_token_ok(match, supplied)


@app.get("/api/battles/<battle_id>")
def battle_status(battle_id):
    match = _get_battle_or_404(battle_id)
    if match is None:
        return jsonify(error="Battle not found or expired."), 404
    if not _authorize_battle(match):
        return jsonify(error="Invalid battle token."), 401
    with match["lock"]:
        return jsonify(_battle_snapshot(match))


@app.post("/api/battles/<battle_id>/move")
def battle_submit_move(battle_id):
    match = _get_battle_or_404(battle_id)
    if match is None:
        return jsonify(error="Battle not found or expired."), 404
    if not _authorize_battle(match):
        return jsonify(error="Invalid battle token."), 401

    data = request.get_json(silent=True) or {}
    uci = str(data.get("uci", "")).strip()
    with match["lock"]:
        board = match["board"]
        if match["status"] != "active":
            return jsonify(error="Battle is already finished.", **_battle_snapshot(match)), 409
        if board.turn != match["external_color"]:
            return jsonify(error="It is StrongChess's turn. Poll the battle status."), 409
        try:
            move = chess.Move.from_uci(uci)
        except ValueError:
            return jsonify(error="Move must be a valid UCI string, such as e2e4 or a7a8q."), 400
        if move not in board.legal_moves:
            return jsonify(error="Illegal move.", legal_moves_uci=[m.uci() for m in board.legal_moves]), 400

        san = board.san(move)
        moving_color = "white" if board.turn == chess.WHITE else "black"
        board.push(move)
        match["moves"].append({
            "ply": board.ply(),
            "color": moving_color,
            "source": "external",
            "uci": move.uci(),
            "san": san,
        })
        _finish_match(match)

        try:
            if match["status"] == "active" and board.turn == match["strongchess_color"]:
                _strongchess_move(match)
        except Exception as exc:
            app.logger.exception("StrongChess battle move failed")
            match["status"] = "error"
            match["termination"] = "engine_error"
            match["result"] = None
            return jsonify(error=f"StrongChess engine error: {exc}", **_battle_snapshot(match)), 500

        return jsonify(_battle_snapshot(match))


# ----------------------------- Live room play -----------------------------

@socketio.on("room_join")
def room_join(data):
    data = data or {}
    code = str(data.get("code", "")).strip().upper()
    if not code or len(code) > 12:
        emit("room_error", {"error": "Invalid room code."})
        return
    with _rooms_lock:
        room = _rooms.setdefault(code, {
            "board": chess.Board(),
            "players": [],
            "names": {},
        })
        if request.sid not in room["players"] and len(room["players"]) < 2:
            room["players"].append(request.sid)
        room["names"][request.sid] = str(data.get("name", "Player"))[:24]
        if room["players"][0] == request.sid:
            role = "white"
        elif len(room["players"]) > 1 and room["players"][1] == request.sid:
            role = "black"
        else:
            role = "spectator"
        fen = room["board"].fen()
        players = [room["names"].get(s, "Player") for s in room["players"]]
    join_room(code)
    emit("room_state", {"code": code, "role": role, "fen": fen, "players": players}, to=request.sid)
    socketio.emit("room_update", {"fen": fen, "players": players}, to=code)


@socketio.on("room_move")
def room_move(data):
    data = data or {}
    code = str(data.get("code", "")).strip().upper()
    uci = str(data.get("uci", ""))
    with _rooms_lock:
        room = _rooms.get(code)
        if not room or request.sid not in room["players"]:
            emit("room_error", {"error": "You are not a player in this room."})
            return
        board = room["board"]
        player_index = room["players"].index(request.sid)
        if (player_index == 0) != board.turn:
            emit("room_error", {"error": "It is not your turn."})
            return
        try:
            move = chess.Move.from_uci(uci)
        except ValueError:
            emit("room_error", {"error": "Invalid move."})
            return
        if move not in board.legal_moves:
            emit("room_error", {"error": "Illegal move."})
            return
        san = board.san(move)
        board.push(move)
        fen = board.fen()
        over = _game_over(board)
        result = board.result(claim_draw=True) if over else None
    socketio.emit("room_update", {"fen": fen, "san": san, "over": over, "result": result}, to=code)


@socketio.on("disconnect")
def disconnected():
    sid = request.sid
    with _rooms_lock:
        for code, room in list(_rooms.items()):
            if sid in room["players"]:
                room["players"].remove(sid)
                room["names"].pop(sid, None)
                socketio.emit(
                    "room_update",
                    {
                        "fen": room["board"].fen(),
                        "players": [room["names"].get(s, "Player") for s in room["players"]],
                        "notice": "A player disconnected.",
                    },
                    to=code,
                )


if __name__ == "__main__":
    socketio.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        debug=False,
        # Development server only. Production uses the Gunicorn command in Dockerfile.
        allow_unsafe_werkzeug=True,
    )
