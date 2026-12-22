"""
Generic StrongChess Arena client template.

1) Set STRONGCHESS_URL, BATTLE_ID, BATTLE_TOKEN.
2) Implement choose_move_with_your_model() using your own chess model.
3) It receives the current FEN and legal UCI moves. Return exactly one legal UCI move.
"""
import os
import time
import requests

BASE_URL = os.environ["STRONGCHESS_URL"].rstrip("/")
BATTLE_ID = os.environ["BATTLE_ID"]
TOKEN = os.environ["BATTLE_TOKEN"]
POLL_SECONDS = 1.0

session = requests.Session()
session.headers.update({"Authorization": f"Bearer {TOKEN}"})


def choose_move_with_your_model(fen: str, legal_moves_uci: list[str]) -> str:
    # TODO: Call your own model here.
    # Important: return one move from legal_moves_uci, in UCI notation (e.g. "e2e4").
    # The server rejects illegal moves.
    raise NotImplementedError("Connect your chess model in this function.")


def main():
    status_url = f"{BASE_URL}/api/battles/{BATTLE_ID}"
    move_url = status_url + "/move"

    while True:
        response = session.get(status_url, timeout=30)
        response.raise_for_status()
        state = response.json()

        if state["status"] != "active":
            print("Battle finished:", state.get("result"), state.get("termination"))
            print(state.get("pgn", ""))
            break

        if not state["external_to_move"]:
            time.sleep(POLL_SECONDS)
            continue

        legal_moves = state.get("legal_moves_uci", [])
        if not legal_moves:
            time.sleep(POLL_SECONDS)
            continue

        uci = choose_move_with_your_model(state["fen"], legal_moves)
        if uci not in legal_moves:
            raise ValueError(f"Your model returned an illegal move: {uci}")

        response = session.post(move_url, json={"uci": uci}, timeout=600)
        if response.status_code == 409:
            # The engine may have completed its turn while the client was thinking.
            continue
        response.raise_for_status()
        print("Played:", uci)
        print("Current result:", response.json().get("result"))


if __name__ == "__main__":
    main()
