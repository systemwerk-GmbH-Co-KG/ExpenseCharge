"""Verspätet gemeldete Karte (HA-Pfad, Alfen).

Die Alfen-Integration meldet die Karte erst aus dem Transaktions-Log — oft
Minuten nach Ladebeginn oder erst nach dem Abstecken. Vorher ging die Ladung
verloren ("Session wird NICHT erfasst"). Jetzt merkt sich das Addon den Beginn
und ordnet die ganze Ladung der Karte zu, sobald sie kommt.
"""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _setup(main, tmp_path, monkeypatch):
    from session_manager import SessionManager
    main.session_manager = SessionManager(db_path=str(tmp_path / "s.db"))
    main.current_config = {"rfid_whitelist": ["EFCD083E"], "wallbox_id": "alfen_eve"}
    main.api_state = {"client": None, "current_energy": None, "wallbox_state": None,
                      "last_update": None}
    main.profile = main.wallbox_profile.resolve_profile({"wallbox_profile": "alfen_eve"})
    main._latest_rfid = None
    main._pending_auth = None
    main._unauth_charge = None
    main._tag_releaser = None
    monkeypatch.setattr(main.session_manager, "debounce_rfid", lambda tag: True)
    return main.profile


async def _energy(main, p, kwh):
    await main.sensor_callback(p.sensor_energy, {"state": str(kwh)})


async def test_card_arriving_during_charging_gets_the_whole_charge(tmp_path, monkeypatch):
    import main
    p = _setup(main, tmp_path, monkeypatch)
    await _energy(main, p, 100.0)
    await main.sensor_callback(p.sensor_state, {"state": "Charging Power On"})
    assert main.session_manager.get_active_session() is None, "ohne Karte noch keine Session"

    await _energy(main, p, 103.0)
    await main.sensor_callback(p.sensor_rfid, {"state": "EFCD083E"})  # Karte kommt spät
    s = main.session_manager.get_active_session()
    assert s is not None and s["start_energy_kwh"] == 100.0, s

    await _energy(main, p, 110.0)
    await main.sensor_callback(p.sensor_state, {"state": "Available"})
    import sqlite3
    row = sqlite3.connect(main.session_manager.db_path).execute(
        "select status,total_kwh from sessions").fetchone()
    assert row == ("completed", 10.0), row


async def test_card_arriving_after_unplug_creates_a_completed_session(tmp_path, monkeypatch):
    import main, sqlite3
    p = _setup(main, tmp_path, monkeypatch)
    await _energy(main, p, 200.0)
    await main.sensor_callback(p.sensor_state, {"state": "Charging Power On"})
    await _energy(main, p, 215.5)
    await main.sensor_callback(p.sensor_state, {"state": "Available"})
    await _energy(main, p, 215.5)
    await main.sensor_callback(p.sensor_rfid, {"state": "EFCD083E"})  # erst jetzt aus dem Log

    rows = sqlite3.connect(main.session_manager.db_path).execute(
        "select status,start_energy_kwh,end_energy_kwh,total_kwh from sessions").fetchall()
    assert rows == [("completed", 200.0, 215.5, 15.5)], rows
    assert main.session_manager.get_active_session() is None


async def test_unknown_card_holds_the_charge_until_classified(tmp_path, monkeypatch):
    """Neue Karte: Ladung wird festgehalten (nicht verloren), aber erst nach Einordnung übertragen."""
    import main, sqlite3
    from utils.hash import hash_rfid
    p = _setup(main, tmp_path, monkeypatch)
    await _energy(main, p, 300.0)
    await main.sensor_callback(p.sensor_state, {"state": "Charging Power On"})
    await main.sensor_callback(p.sensor_rfid, {"state": "DEADBEEF"})  # neu, ohne Lernmodus
    sm = main.session_manager
    assert sm.get_tag("DEADBEEF")["mode"] == "unknown", "neue Karte muss in der Tag-Verwaltung erscheinen"
    await _energy(main, p, 310.0)
    await main.sensor_callback(p.sensor_state, {"state": "Available"})
    row = sqlite3.connect(sm.db_path).execute(
        "select rfid_hash,status,total_kwh,transmitted_at from sessions").fetchall()
    assert row == [(hash_rfid("DEADBEEF"), "completed", 10.0, None)], row

    class Api:
        sent = []
        def transmit_session(self, d):
            self.sent.append(d); return True, None
    api = Api()
    sm.transmit_completed_sessions(api)
    assert api.sent == [], "unbekannte Karte: nichts senden"
    sm.update_tag_by_hash(hash_rfid("DEADBEEF"), "Test", "business")
    sm.transmit_completed_sessions(api)
    assert len(api.sent) == 1 and api.sent[0]["kwh"] == 10.0


async def test_stale_unauthorized_charge_expires(tmp_path, monkeypatch):
    import main, sqlite3
    p = _setup(main, tmp_path, monkeypatch)
    await _energy(main, p, 400.0)
    await main.sensor_callback(p.sensor_state, {"state": "Charging Power On"})
    await main.sensor_callback(p.sensor_state, {"state": "Available"})
    main._unauth_charge["at"] -= main._LATE_TAG_WINDOW + 1
    await main.sensor_callback(p.sensor_rfid, {"state": "EFCD083E"})
    # zu alt → nicht zugeordnet; die Karte startet stattdessen ganz normal eine neue Session
    rows = sqlite3.connect(main.session_manager.db_path).execute(
        "select start_energy_kwh,status from sessions").fetchall()
    assert rows == [(400.0, "active")], rows


async def test_other_card_arriving_during_charge_rebooks_the_session(tmp_path, monkeypatch):
    """Start mit veraltetem anliegendem Tag (Passat), echte Karte (Audi) kommt später."""
    import main, sqlite3
    from utils.hash import hash_rfid
    p = _setup(main, tmp_path, monkeypatch)
    main.current_config["rfid_whitelist"] = ["EFCD083E", "6C62083E"]
    await _energy(main, p, 100.0)
    await main.sensor_callback(p.sensor_rfid, {"state": "EFCD083E"})  # alter Tag
    await main.sensor_callback(p.sensor_state, {"state": "Charging Power On"})
    await main.sensor_callback(p.sensor_rfid, {"state": "6C62083E"})  # echte Karte, später
    await _energy(main, p, 140.0)
    await main.sensor_callback(p.sensor_state, {"state": "Available"})
    rows = sqlite3.connect(main.session_manager.db_path).execute(
        "select rfid_hash,status,total_kwh from sessions").fetchall()
    assert rows == [(hash_rfid("6C62083E"), "completed", 40.0)], rows


async def test_card_does_not_carry_over_to_next_charge(tmp_path, monkeypatch):
    """Nach dem Abstecken darf die alte Karte die nächste Ladung nicht mehr starten."""
    import main
    p = _setup(main, tmp_path, monkeypatch)
    await _energy(main, p, 100.0)
    await main.sensor_callback(p.sensor_rfid, {"state": "EFCD083E"})
    await main.sensor_callback(p.sensor_state, {"state": "Charging Power On"})
    await _energy(main, p, 110.0)
    await main.sensor_callback(p.sensor_state, {"state": "Available"})
    assert main.session_manager.get_active_session() is None
    await main.sensor_callback(p.sensor_state, {"state": "Charging Power On"})  # nächstes Auto, keine Karte
    assert main.session_manager.get_active_session() is None, "alte Karte darf nicht wiederverwendet werden"
