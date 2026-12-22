# StrongChess Ultimate

A self-hostable chess site backed by the Stockfish UCI engine.

## Main features

- Full-strength Stockfish play (no Elo or Skill Level handicap).
- Automatic CPU/RAM detection for Threads and Hash.
- MultiPV position analysis.
- Deep background analysis jobs.
- PGN upload and final-position loading.
- Socket.IO live room play.
- Bot Arena API: connect a separate chess model/agent and play a complete game against StrongChess.
- Optional Syzygy tablebase path.

## Important engine version note

The web app is UCI-engine agnostic. Install the official Stockfish 19 stable universal binary for the strongest stable baseline, then set `STOCKFISH_PATH` to that executable. The official download page is:
https://stockfishchess.org/download/

The Stockfish 19 release notes describe its SFNNv16 NNUE update and universal binaries. If you choose a newer development build, note that official development snapshots are pre-release builds and can contain bugs.

The Dockerfile installs the distribution's `stockfish` package as a convenient starter. Distribution packages can lag behind official releases. For the strongest setup, mount/use the official Stockfish binary instead:
```bash
docker run --rm -p 8000:8000 \
  -v /srv/stockfish/stockfish:/opt/stockfish/stockfish \
  -e STOCKFISH_PATH=/opt/stockfish/stockfish \
  -e MAX_THREADS=0 -e MAX_HASH_MB=0 \
  -e SECRET_KEY='replace-with-a-long-random-secret' \
  -e ARENA_CREATE_KEY='replace-with-a-separate-long-secret' \
  strongchess-ultimate
```

## Local run

Install Python 3.10+ and Stockfish, then:
```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export STOCKFISH_PATH=/path/to/stockfish
export MAX_THREADS=0
export MAX_HASH_MB=0
export SECRET_KEY='replace-me'
python app.py
```
Open http://localhost:8000.

## Docker run

```bash
docker build -t strongchess-ultimate .
docker run -d --name strongchess \
  -p 8000:8000 \
  -e SECRET_KEY='replace-with-a-long-random-secret' \
  -e ARENA_CREATE_KEY='another-long-random-secret' \
  -e MAX_THREADS=0 -e MAX_HASH_MB=0 \
  strongchess-ultimate
```

`MAX_THREADS=0` and `MAX_HASH_MB=0` mean automatic sizing. Thread detection respects CPU affinity and cgroup CPU quota where available. Hash defaults to around half of detected RAM, capped at 16 GB. Set explicit values only after checking your host/container limits.

## Bot Arena API

The web UI creates a match and shows a one-time API token. The competitor receives the FEN and legal UCI moves by polling status, then submits its move.

### Create a battle

```http
POST /api/battles
Content-Type: application/json
X-Arena-Key: YOUR_ARENA_CREATE_KEY
```

```json
{
  "external_color": "black",
  "think_seconds": 30,
  "max_plies": 300
}
```

The response contains:
- `battle_id`
- `api_token` (shown only once)
- `fen`, `turn`, `status`, and current match data

If `ARENA_CREATE_KEY` is not configured, creating battles is open to anyone who can reach the site. Configure it for public hosting.

### Poll current match state

```http
GET /api/battles/BATTLE_ID
Authorization: Bearer API_TOKEN
```

The response includes:
- `fen`
- `external_to_move`
- `legal_moves_uci`
- move list, PGN, current status and result

### Submit a move

```http
POST /api/battles/BATTLE_ID/move
Authorization: Bearer API_TOKEN
Content-Type: application/json
```

```json
{"uci": "e7e5"}
```

The server validates legality, applies the move, and makes StrongChess reply when it is its turn. The request can take as long as the configured Stockfish think time.

### Adapt your model

See `examples/opponent_bot_template.py`. Implement `choose_move_with_your_model(fen, legal_moves_uci)` so your chess model returns one legal UCI move. The template handles polling, authentication, move submission, and final PGN retrieval.

## Strength tuning

- Use the official universal Stockfish binary that matches your platform.
- Give the process as many real CPU cores as your host can spare.
- Give Hash memory only within the container's actual RAM limit; the app auto-detects this by default.
- Increase `STOCKFISH_MOVE_SECONDS` or the per-match `think_seconds` to let it search longer.
- For engine-vs-engine comparisons, keep time per move, opening positions, colors, and hardware conditions equal across test sets.
- Optional  Syzygy endgame tablebases can be configured with `SYZYGY_PATH`. Provide the directory containing the tablebase files; they are not bundled.

There is no single setting that guarantees a specific Elo rating. Results depend on the exact Stockfish build, CPU architecture, search time, memory, and match conditions.

## Production/security limitations

This is a deployable starter, not a fully hardened public chess service:
- Battle records, online rooms, and deep-analysis jobs are stored in process memory and disappear after restart.
- Use one application worker for this starter. Multiple workers require shared storage and Socket.IO coordination (for example Redis).
- For public hosting, add rate limiting, authentication, quotas, HTTPS, and reverse-proxy protections.
- Configure `CORS_ORIGINS` to your own domain rather than `*`.
- Configure both `SECRET_KEY` and `ARENA_CREATE_KEY`.
- Bot Arena tokens are shown only once and stored hashed in memory.
- Deep analysis may occupy the single Stockfish process; concurrent engine calls are serialized to protect stability.
- Keep CPU/RAM limits aligned with `MAX_THREADS` and `MAX_HASH_MB`.
- Front-end assets use public CDNs; self-host them if you need deterministic/offline delivery.
