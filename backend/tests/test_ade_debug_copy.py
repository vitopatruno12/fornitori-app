from app.integrations.ade.playwright_client import debug_download_name, is_repeated_debug_copy
from app.integrations.ade.state import load_state, save_state


def test_debug_copy_keeps_one_hash_prefix():
  sha = "e9ade48b93c6" + ("0" * 52)
  first = debug_download_name(sha, "IT00000000000_esempio.xml.p7m")
  again = debug_download_name(sha, first)
  stacked = debug_download_name(sha, "e9ade48b93c6_" + first)
  assert first == "e9ade48b93c6_IT00000000000_esempio.xml.p7m"
  assert again == first
  assert stacked == first


def test_repeated_debug_copy_is_skipped_on_sweep():
  assert is_repeated_debug_copy("e9ade48b93c6_e9ade48b93c6_IT00000000000_esempio.xml.p7m")
  assert not is_repeated_debug_copy("e9ade48b93c6_IT00000000000_esempio.xml.p7m")
  assert not is_repeated_debug_copy("181226140634000000000620090203_fileProdotto1.zip")


def test_sent_hashes_keep_more_than_five_thousand(tmp_path):
  path = tmp_path / "ade_agent_state.json"
  hashes = [f"{i:064x}" for i in range(6000)]
  save_state(path, {"profiles": {"mediazione": {"sent_hashes": hashes}}})
  loaded = load_state(path)
  assert len(loaded["profiles"]["mediazione"]["sent_hashes"]) == 6000
