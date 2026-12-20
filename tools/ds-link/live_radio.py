"""UDP transport between the DS radio test and an opt-in melonDS build."""

from collections import deque
import errno
import os
import select
import socket
import struct
import time

RADIO_ADDRESS = ("127.0.0.1", 31987)
EMULATOR_ADDRESS = ("127.0.0.1", 31988)
MESSAGE = struct.Struct("<BI")
SEND_PACKET, SEND_POLL, SEND_ACK, RECV_MANAGEMENT, RECV_REPLY, SEND_TIMED_POLL = range(1, 7)
MP_END = 7
POLL_MAC = bytes.fromhex("0309bf000000")
ACK_MAC = bytes.fromhex("0309bf000003")
MINIGAMES_GAME_ID = "51014000"


def radio_ack_for_poll(data, host_mac):
    if len(data) < 44 or data[8] != 20 or data[38:40] != b"\x02\x00":
        return None
    cmdcount, sequence = struct.unpack_from("<HH", data)
    return struct.pack("<HH6s6s6sHHH", 0x0218, 0, ACK_MAC, host_mac, host_mac,
                       sequence, cmdcount, 0)


def is_minigames_lobby(vendor):
    return vendor[28:36] == MINIGAMES_GAME_ID


def lobby_ready(vendor):
    # NSMB briefly advertises a 24-byte placeholder before its minigame
    # lobby advertises the full bootstrap information.
    return not is_minigames_lobby(vendor) or vendor[2:4] != "18"


def lobby_beacon(data, host_mac):
    # The TX buffer ends in four bytes reserved for the FCS.
    if len(data) < 40 or data[:2] != b"\x80\x00" or data[10:22] != host_mac * 2:
        return None
    frame = bytearray(data[:-4])
    interval = struct.unpack_from("<H", frame, 32)[0]
    offset = 36
    vendor = None
    while offset + 2 <= len(frame):
        tag, length = frame[offset:offset + 2]
        end = offset + 2 + length
        if end > len(frame):
            return None
        if tag == 3 and length == 1:
            frame[offset + 2] = 1
        elif tag == 221 and length >= 18 and frame[offset + 2:offset + 6] == bytes.fromhex("0009bf00"):
            # Nintendo multiplayer beacons share the lobby header. The game data
            # after it can differ in length between games and modes.
            vendor = frame[offset:end].hex()
        offset = end
    if interval and vendor and offset == len(frame):
        return frame, interval, vendor
    return None


def radio_frame(packet, channel):
    if len(packet) < 8 or packet[0] != 0:
        return None
    offset = int.from_bytes(packet[2:4], "little")
    present = int.from_bytes(packet[4:8], "little")
    field = 8
    bitmap = present
    while bitmap & (1 << 31):
        if field + 4 > offset:
            return None
        bitmap = int.from_bytes(packet[field:field + 4], "little")
        field += 4
    if present & 1:
        field = (field + 7) & ~7
        field += 8
    flags = packet[field] if present & 2 and field < offset else 0
    if flags & 0x40 or not 24 <= len(packet) - offset <= 1008 or offset < 8:
        return None
    frame = packet[offset:]
    if not flags & 0x10:
        frame += bytes(4)
    header = bytearray(12)
    header[8] = 20
    header[9] = channel
    struct.pack_into("<H", header, 10, len(frame))
    return bytes(header) + frame


class JoinRelay:
    """Keep the physical authentication and the emulator's join in order."""

    def __init__(self, host_mac, client_mac, forward, relay_departure=False):
        self.host_mac = host_mac
        self.client_mac = client_mac
        self.forward = forward
        self.relay_departure = relay_departure
        self.management = self.auth_responses = self.assoc_responses = self.departures = 0
        self.reset()

    def reset(self):
        self.auth_sequence = None
        self.authenticated = False
        self.established = False
        self.assoc_sequence = None
        self.queued_assoc = None

    def send_to_emulator(self, packet):
        self.forward(packet)
        self.management += 1
        if self.management <= 6:
            print(f"Forwarded DSi management frame 0x{packet[12]:02x} to melonDS.", flush=True)

    def from_dsi(self, packet):
        frame = packet[12:]
        subtype = frame[0] & 0xfc
        sequence = frame[22:24]
        if subtype == 0xb0 and frame[24:30] == b"\x00\x00\x01\x00\x00\x00":
            if sequence != self.auth_sequence:
                self.reset()
                self.auth_sequence = sequence
                self.send_to_emulator(packet)
        elif subtype in (0x00, 0x20) and self.auth_sequence is not None:
            if self.assoc_sequence != sequence:
                self.assoc_sequence = sequence
                if self.authenticated:
                    self.send_to_emulator(packet)
                else:
                    self.queued_assoc = packet
        elif subtype in (0xa0, 0xc0):
            if self.relay_departure and self.authenticated:
                self.send_to_emulator(packet)
                self.departures += 1
                print("Forwarded the DSi's departure from the minigames lobby to melonDS.", flush=True)
            self.reset()

    def from_emulator(self, frame):
        if frame[4:22] != self.client_mac + self.host_mac * 2:
            return
        subtype = frame[0] & 0xfc
        if subtype == 0xb0 and frame[24:30] == b"\x00\x00\x02\x00\x00\x00":
            if self.auth_sequence is None or self.authenticated:
                return
            self.authenticated = True
            self.auth_responses += 1
            print("melonDS accepted authentication.", flush=True)
            if self.queued_assoc is not None:
                self.send_to_emulator(self.queued_assoc)
                self.queued_assoc = None
        elif subtype in (0x10, 0x30) and self.authenticated and len(frame) >= 30:
            status, aid = struct.unpack_from("<HH", frame, 26)
            self.established = status == 0 and aid & 0x3fff == 1
            self.assoc_responses += 1
            print(f"melonDS association response: status {status}, AID {aid & 0x3fff}.", flush=True)


class LiveRadio:
    def __init__(self, host_mac, client_mac, is_reply, emulator_pid=None,
                 radio_address=RADIO_ADDRESS, emulator_address=EMULATOR_ADDRESS):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.bind(radio_address)
        self.socket.connect(emulator_address)
        self.host_mac = host_mac
        self.client_mac = client_mac
        self.is_reply = is_reply
        self.channel = 0
        self.emulator = os.pidfd_open(emulator_pid) if emulator_pid is not None else None
        self.remote_peer = emulator_address != EMULATOR_ADDRESS

    def ready(self, sources, timeout):
        if self.emulator is None:
            return select.select(sources, [], [], timeout)[0]
        ready = select.select([*sources, self.emulator], [], [], timeout)[0]
        return None if self.emulator in ready else ready

    def read_emulator(self):
        message = self.socket.recv(2048)
        if len(message) == MESSAGE.size:
            kind, sequence = MESSAGE.unpack(message)
            return (kind, sequence, b"") if kind == MP_END else None
        if len(message) < MESSAGE.size + 40:
            return None
        kind, sequence = MESSAGE.unpack_from(message)
        data = message[MESSAGE.size:]
        if int.from_bytes(data[10:12], "little") != len(data) - 12:
            return None
        return kind, sequence, data

    def wait_for_lobby(self):
        deadline = time.monotonic() + 60
        print("Create the multiplayer lobby in the test melonDS window.", flush=True)
        while (remaining := deadline - time.monotonic()) > 0:
            ready = self.ready([self.socket], remaining)
            if ready is None:
                raise RuntimeError("The test melonDS window closed before the lobby opened.")
            if not ready:
                break
            message = self.read_emulator()
            if message and message[0] == SEND_PACKET:
                data = message[2]
                live = lobby_beacon(data[12:], self.host_mac)
                if live and data[9] and lobby_ready(live[2]):
                    self.channel = data[9]
                    vendor = bytes.fromhex(live[2])
                    print(f"Nintendo lobby detected on emulated channel {self.channel} "
                          f"(game ID {vendor[14:18].hex()}, {vendor[1]}-byte vendor data).", flush=True)
                    return live
        raise RuntimeError("No Nintendo multiplayer lobby beacon arrived from melonDS.")

    def relay(self, radio, host, associated, radiotap, vendor, change_lobby=None):
        session = vendor[28:40]
        game = session[:8]
        seen_sessions = {session}
        polls = replies = acknowledgements = missed_acks = game_replies = beacons = 0
        latency_limits = (1, 2, 3, 4, 6, 10, 15)
        latencies = [0] * (len(latency_limits) + 1)
        client_round_trips = [0] * (len(latency_limits) + 1)
        remote_poll = None
        local_ack_sequences = deque(maxlen=32)
        local_acks = late_phone_replies = 0
        join = JoinRelay(
            self.host_mac, self.client_mac,
            lambda packet: self.socket.send(MESSAGE.pack(RECV_MANAGEMENT, 0) + packet),
            relay_departure=change_lobby is not None,
        )
        pending = None
        radio_error = None
        trace = deque(maxlen=36)
        trace_start = time.monotonic()

        def record(event, sequence, detail):
            trace.append((int((time.monotonic() - trace_start) * 1000), event, sequence, detail))

        print("Live radio listening. Join the hosted group from the DS.", flush=True)
        try:
            while True:
                if host.poll() is not None:
                    raise RuntimeError("hostapd stopped during the live bridge test.")
                ready = self.ready([self.socket, radio], 0.25)
                if ready is None:
                    print("Test melonDS closed; stopping the radio capture.", flush=True)
                    break
                for incoming in ready:
                    if incoming is self.socket:
                        message = self.read_emulator()
                        if not message:
                            continue
                        kind, sequence, data = message
                        if kind == MP_END:
                            record("emulator MP_End", sequence, 0)
                            continue
                        if kind == SEND_PACKET:
                            live = lobby_beacon(data[12:], self.host_mac)
                            if live:
                                beacon, interval, updated_vendor = live
                                updated_session = updated_vendor[28:40]
                                if not lobby_ready(updated_vendor) or not 1 <= data[9] <= 14:
                                    continue
                                if updated_session != session:
                                    if (change_lobby is None or updated_session[:8] != game
                                            or updated_session in seen_sessions):
                                        continue
                                    associated.clear()
                                    join.reset()
                                    pending = None
                                    local_ack_sequences.clear()
                                    change_lobby(interval, updated_vendor)
                                    self.channel = data[9]
                                    print(f"Minigames lobby changed from {session} to {updated_session} "
                                          f"on emulated channel {self.channel}.", flush=True)
                                    session = updated_session
                                    seen_sessions.add(session)
                                if data[9] == self.channel:
                                    radio.send(radiotap + beacon)
                                    beacons += 1
                            elif data[9] == self.channel:
                                frame = data[12:-4]
                                if (change_lobby is not None and (frame[0] & 0xfc) in (0xa0, 0xc0)
                                        and frame[4:22] == self.client_mac + self.host_mac * 2):
                                    if associated.is_set() and join.established:
                                        radio.send(radiotap + frame)
                                        print("Forwarded melonDS's minigames departure frame to the DSi.", flush=True)
                                else:
                                    join.from_emulator(frame)
                            continue
                        if data[9] != self.channel:
                            continue
                        frame = data[12:-4]
                        if frame[10:22] != self.host_mac * 2:
                            continue
                        subtype = frame[0] & 0xfc
                        if kind in (SEND_POLL, SEND_TIMED_POLL) and subtype == 0x28 and frame[4:10] == POLL_MAC:
                            if associated.is_set():
                                started = time.perf_counter_ns()
                                ack_frame = radio_ack_for_poll(data, self.host_mac) if (
                                    self.remote_peer and kind == SEND_TIMED_POLL and join.established
                                ) else None
                                pending = (sequence, started, ack_frame)
                                if self.remote_peer:
                                    remote_poll = (sequence, started)
                            elif not (change_lobby is not None and join.departures
                                      and len(frame) >= 28 and frame[26:28] == b"\x00\x00"):
                                continue
                            else:
                                pending = None
                            radio.send(radiotap + frame)
                            record("poll queued", sequence, len(frame))
                            polls += 1
                            if polls == 1:
                                print("First live melonDS poll sent to the DSi.", flush=True)
                        elif (kind == SEND_ACK and associated.is_set() and subtype == 0x18
                              and frame[4:10] == ACK_MAC):
                            if sequence in local_ack_sequences:
                                local_ack_sequences.remove(sequence)
                                if len(frame) >= 28 and frame[26] & 2:
                                    late_phone_replies += 1
                            else:
                                radio.send(radiotap + frame)
                            acknowledgements += 1
                            if remote_poll is not None and remote_poll[0] == sequence:
                                elapsed_ms = (time.perf_counter_ns() - remote_poll[1]) / 1_000_000
                                bucket = next((i for i, limit in enumerate(latency_limits) if elapsed_ms <= limit),
                                              len(latency_limits))
                                client_round_trips[bucket] += 1
                                remote_poll = None
                            if len(frame) >= 28 and frame[26] & 2:
                                missed_acks += 1
                            record("emulator ACK mask", sequence, frame[26] if len(frame) >= 28 else 0)
                        continue

                    packet = radio.recv(8192)
                    ds_frame = radio_frame(packet, self.channel)
                    if ds_frame is None:
                        continue
                    frame = ds_frame[12:]
                    if frame[4:16] != self.host_mac + self.client_mac:
                        continue
                    if pending is not None and self.is_reply(packet):
                        sequence, started_ns, ack_frame = pending
                        record("DS reply", sequence, len(frame))
                        if ack_frame is not None:
                            radio.send(radiotap + ack_frame)
                            local_ack_sequences.append(sequence)
                            local_acks += 1
                            record("local ACK queued", sequence, 0)
                        elapsed_ms = (time.perf_counter_ns() - started_ns) / 1_000_000
                        bucket = next((i for i, limit in enumerate(latency_limits) if elapsed_ms <= limit),
                                      len(latency_limits))
                        latencies[bucket] += 1
                        self.socket.send(MESSAGE.pack(RECV_REPLY, sequence) + ds_frame)
                        pending = None
                        replies += 1
                        if len(frame) >= 80:
                            game_replies += 1
                        if replies in (1, 8, 32) or replies % 128 == 0:
                            print(f"Forwarded {replies} DSi replies to melonDS.", flush=True)
                    else:
                        if (frame[0] & 0xfc) in (0xa0, 0xc0):
                            record("DS leave", 0, int.from_bytes(frame[24:26], "little"))
                        join.from_dsi(ds_frame)
        except KeyboardInterrupt:
            print("Stopped the live radio test.", flush=True)
        except OSError as error:
            if error.errno not in (errno.ENETDOWN, errno.ENODEV):
                raise
            radio_error = error
        print(f"Live summary: {beacons} lobby beacons, {join.management} management frames, "
              f"{join.auth_responses} melonDS authentication responses, "
              f"{join.assoc_responses} melonDS association responses, {join.departures} DSi departures, "
              f"{polls} polls, {replies} replies "
              f"({game_replies} with game data), {acknowledgements} host acknowledgements "
              f"({missed_acks} marked no client reply).", flush=True)
        if replies:
            labels = [f"up to {limit} ms" for limit in latency_limits] + ["over 15 ms"]
            print("Poll to reply counts by latency bucket: " +
                  ", ".join(f"{label}: {total}" for label, total in zip(labels, latencies)), flush=True)
        if local_acks:
            print(f"Radio relay sent {local_acks} local radio acknowledgments. "
                  f"Android reported {late_phone_replies} of these replies missed.", flush=True)
        if any(client_round_trips):
            labels = [f"up to {limit} ms" for limit in latency_limits] + ["over 15 ms"]
            print("Poll to Android acknowledgment counts by latency bucket: " +
                  ", ".join(f"{label}: {total}" for label, total in zip(labels, client_round_trips)), flush=True)
        if trace:
            print("Recent multiplayer events (ms since relay started):", flush=True)
            for elapsed, event, sequence, detail in trace:
                print(f"{elapsed:6d} {event}: seq={sequence} detail={detail}", flush=True)
        if radio_error is not None:
            raise SystemExit("The USB Wi-Fi radio went offline during the match.") from radio_error
