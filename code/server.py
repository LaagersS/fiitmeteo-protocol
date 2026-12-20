import ipaddress
import json
import secrets
import socket
import threading
import time
from datetime import datetime, timezone

from binary_protocol import Codec, SENSOR_TYPES

SERVER_IP = "0.0.0.0" # listen on all network interfaces
SERVER_PORT = 9000
LOG_FILE = "server.log"
SOURCE = "SERVER" # SOURCE column in the log

BUFFER_SIZE = 2048 # max size of one received datagram in bytes
MONITOR_STEP = 0.5 # how often the monitor thread checks the sessions

SOCKET_TIMEOUT = 1 # recvfrom() returns every second, so the thread can stop
IDLE_TIMEOUT = 15 # seconds without DATA before SENSOR IDLE
KEEPALIVE_INTERVAL = 5 # seconds between KEEPALIVE messages
MAX_KEEPALIVES = 3 # unanswered KEEPALIVEs before SENSOR DISCONNECTED
HEADER_FIELDS = ["type", "seq", "sensor_id", "token"]


# log line: TIMESTAMP | TYPE | LEVEL | SOURCE | MESSAGE
class Logger:
    def __init__(self, file_name, console=False):
        self.file_name = file_name
        self.console = console
        self.lock = threading.Lock()

    # current UTC time with milliseconds, for example: 2026-11-20T09:12:03.456Z
    def timestamp(self):
        now = datetime.now(timezone.utc)
        return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"

    # builds one log line, appends it to the file and prints it if console is on
    def log(self, log_type, level, source, text):
        line = f"{self.timestamp()} | {log_type} | {level} | {source} | {text}"
        with self.lock:
            with open(self.file_name, "a", encoding="utf-8") as file:
                file.write(line + "\n")
            if self.console:
                print(line)

    # local event (start, error, SENSOR IDLE)
    def system(self, level, source, text):
        self.log("SYSTEM", level, source, text)

    # sent or received protocol message (full content)
    def message(self, level, source, text):
        self.log("MESSAGE", level, source, text)

# data of one registered sensor
class SensorSession:
    def __init__(self, sensor_id, sensor_type, address, register_seq):
        self.sensor_id = sensor_id
        self.sensor_type = sensor_type
        self.address = address
        self.register_seq = register_seq
        self.last_data_seq = register_seq
        self.suppress_acks = 0
        self.token = secrets.token_hex(4)
        self.state = "ACTIVE"
        self.last_data_time = time.time()
        self.unanswered = 0
        self.next_keepalive_time = 0

# main server: socket, receive and monitor threads, message handling
class Server:
    def __init__(self, ip, port, logger):
        self.logger = logger
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM) # (IPv4, UDP)
        # if port is busy, close socket and pass error up
        try:
            self.sock.bind((ip, port))
        except OSError:
            self.sock.close()
            raise
        self.sock.settimeout(SOCKET_TIMEOUT) # recvfrom() waits max 1 s, so receive_loop can check self.running and stop
        self.seq = 0
        self.sessions = {}
        self.lock = threading.Lock()
        self.running = False
        self.receive_thread = None
        self.monitor_thread = None
        self.logger.system("INFO", SOURCE, f"Server listening on {ip}:{port}")

    def start(self):
        self.running = True
        self.receive_thread = threading.Thread(target=self.receive_loop, daemon=True)  # receive thread - recvfrom + handle
        self.receive_thread.start()
        self.monitor_thread = threading.Thread(target=self.monitor_loop, daemon=True) # monitor thread - IDLE, KEEPALIVE
        self.monitor_thread.start()

    # monitor thread: IDLE, KEEPALIVE, DISCONNECTED
    def monitor_loop(self):
        while self.running:
            with self.lock:
                now = time.time() # one fixed time for all sessions in this pass
                for session in list(self.sessions.values()):
                    self.check_session(session, now)
            time.sleep(MONITOR_STEP)

    # monitor thread: IDLE, KEEPALIVE, DISCONNECTED
    def check_session(self, session, now):
        if session.state == "ACTIVE":
            if now - session.last_data_time >= IDLE_TIMEOUT:
                session.state = "IDLE"
                session.unanswered = 0
                self.logger.system("WARNING", SOURCE, f"SENSOR IDLE: {session.sensor_id}, no DATA for {IDLE_TIMEOUT} s")
                self.send_keepalive(session, now)
            return
        if now < session.next_keepalive_time:
            return
        if session.unanswered >= MAX_KEEPALIVES:
            del self.sessions[session.sensor_id]
            self.logger.system("WARNING", SOURCE, f"SENSOR DISCONNECTED: {session.sensor_id}, token {session.token} is no longer valid")
            return
        self.send_keepalive(session, now)

    # send keepalive to tester
    def send_keepalive(self, session, now):
        session.unanswered += 1
        session.next_keepalive_time = now + KEEPALIVE_INTERVAL
        message = {
            "type": "KEEPALIVE",
            "seq": self.next_seq(),
            "sensor_id": session.sensor_id,
            "token": session.token,
        }
        self.send_message(message, session.address)

    # receive thread (waiting for packets)
    def receive_loop(self):
        while self.running:
            try:
                data, address = self.receive()
            except socket.timeout:
                continue
            except ConnectionError:
                continue
            with self.lock:
                self.handle(data, address)

    # one packet: raw bytes + address of the sender
    def receive(self):
        data, address = self.sock.recvfrom(BUFFER_SIZE)
        return data, address

    # dict -> bytes (binary codec), sends it and logs it as JSON (readable)
    def send_message(self, message, address):
        data = Codec.encode(message)
        self.send(data, address)
        self.logger.message("INFO", SOURCE, f"Sent to {address[0]}:{address[1]}: {json.dumps(message)}")

    # sends bytes (sendto); on error writes ERROR to the log, no crash
    def send(self, data, address):
        try:
            self.sock.sendto(data, address)
        except OSError as error:
            self.logger.system("ERROR", SOURCE, f"Cannot send to {address[0]}:{address[1]}: {error}")

    # returns the next sequence number of the server
    def next_seq(self):
        self.seq += 1
        return self.seq

    # bytes -> dict, checks CRC, then calls the handler for the type
    def handle(self, data, address):
        try:
            message = Codec.decode(data)
        except ValueError as error:
            self.logger.system("ERROR", SOURCE, f"Invalid message from {address[0]}:{address[1]} ({error}): {data.hex(' ')}")
            return
        text = json.dumps(message)  # readable form for the log
        self.logger.message("INFO", SOURCE, f"Received from {address[0]}:{address[1]}: {text}")
        if not Codec.crc_ok(data):
            self.logger.system("WARNING", SOURCE, f"Integrity check failed (CRC): {text}")
            if message["type"] == "DATA":
                self.send_retransmit(message, address)
            return

        try:
            if message.get("type") == "REGISTER":
                self.handle_register(message, address)
            elif message.get("type") == "DATA":
                self.handle_data(message, address)
            elif message.get("type") == "ACK":
                self.handle_ack(message, address)
            else:
                self.reject_malformed(message, address, f"Unknown message type: {message.get('type')}")
        except KeyError as error:
            self.reject_malformed(message, address, f"Missing field {error}")

    # REJECT only if we know sensor_id and seq
    def reject_malformed(self, message, address, problem):
        if "sensor_id" in message and "seq" in message:
            self.logger.system("WARNING", SOURCE, problem)
            self.send_reject(message, address, "MALFORMED")
        else:
            self.logger.system("WARNING", SOURCE, f"{problem}, no sensor_id or seq, message ignored")

    # gives a token to a new sensor
    def handle_register(self, message, address):
        sensor_id = message["sensor_id"]
        sensor_type = message["sensor_type"]

        if sensor_type not in SENSOR_TYPES:
            self.send_reject(message, address, "UNKNOWN_SENSOR_TYPE")
            return

        session = self.sessions.get(sensor_id)
        if session is not None:
            if session.address == address and session.register_seq == message["seq"]:
                self.logger.system("INFO", SOURCE, f"{sensor_id}: repeated REGISTER, sending the same token again")
                self.send_ack(session, message["seq"])
            else:
                self.send_reject(message, address, "DUPLICATE_ID")
            return

        session = SensorSession(sensor_id, sensor_type, address, message["seq"])
        self.sessions[sensor_id] = session
        self.logger.system("INFO", SOURCE, f"{sensor_id} ({sensor_type}) registered, token {session.token}")
        self.send_ack(session, message["seq"])

    # сhecks the token, then saves the values and sends ACK
    def handle_data(self, message, address):
        sensor_id = message["sensor_id"]
        session = self.sessions.get(sensor_id)
        if session is None or message.get("token") != session.token:
            self.send_reject(message, address, "INVALID_TOKEN")
            return
        session.address = address
        session.last_data_time = time.time()
        if session.state == "IDLE":
            session.state = "ACTIVE"
            self.logger.system("INFO", SOURCE, f"{sensor_id}: DATA received again, sensor is ACTIVE")

        if session.suppress_acks > 0:
            session.suppress_acks -= 1
            self.logger.system("NOTICE", SOURCE, f"{sensor_id}: ACK suppressed for DATA {message['seq']} ({session.suppress_acks} left)")
            return

        if message["seq"] <= session.last_data_seq:
            self.logger.system("DEBUG", SOURCE, f"{sensor_id}: duplicate DATA {message['seq']}, ACK sent again")
            self.send_ack(session, message["seq"])
            return
        session.last_data_seq = message["seq"]

        values = {}
        for name, value in message.items():
            if name not in HEADER_FIELDS:
                values[name] = value
        self.logger.system("INFO", SOURCE, f"DATA from {sensor_id} ({session.sensor_type}): {json.dumps(values)}")
        self.send_ack(session, message["seq"])

    # builds ACK for the given seq (ack_for) and sends it to the sensor
    def send_ack(self, session, ack_for):
        answer = {
            "type": "ACK",
            "seq": self.next_seq(),
            "sensor_id": session.sensor_id,
            "token": session.token,
            "ack_for": ack_for,
        }
        self.send_message(answer, session.address)

    # answer to KEEPALIVE, the sensor is alive
    def handle_ack(self, message, address):
        sensor_id = message["sensor_id"]
        session = self.sessions.get(sensor_id)
        if session is None or message.get("token") != session.token:
            self.send_reject(message, address, "INVALID_TOKEN")
            return
        session.address = address
        session.unanswered = 0
        self.logger.system("INFO", SOURCE, f"{sensor_id}: KEEPALIVE answered, session is alive")

    # asks the sensor to send the corrupted DATA (retransmit_seq) again
    def send_retransmit(self, message, address):
        answer = {
            "type": "RETRANSMIT",
            "seq": self.next_seq(),
            "sensor_id": message["sensor_id"],
            "retransmit_seq": message["seq"],
        }
        self.send_message(answer, address)

    # sends REJECT for the message (reject_for) with the reason why
    def send_reject(self, message, address, reason):
        self.logger.system("WARNING", SOURCE, f"{message['sensor_id']}: REJECT {reason}")
        answer = {
            "type": "REJECT",
            "seq": self.next_seq(),
            "sensor_id": message["sensor_id"],
            "reject_for": message["seq"],
            "reason": reason,
        }
        self.send_message(answer, address)

    # stops both threads, waits for them, then closes the socket
    def quit(self):
        self.running = False
        if self.receive_thread is not None:
            self.receive_thread.join()
        if self.monitor_thread is not None:
            self.monitor_thread.join()
        self.sock.close()
        self.logger.system("INFO", SOURCE, "Server closed")

class AddressInput:
    @staticmethod
    def ask_ip(prompt, default):
        while True:
            text = input(f"{prompt} [{default}]: ").strip() # without spaces
            if text == "":
                return default
            try:
                ipaddress.IPv4Address(text)
                return text
            except ValueError:
                print("Invalid IPv4 address, example: 192.168.1.10")

    @staticmethod
    def ask_port(prompt, default):
        while True:
            text = input(f"{prompt} [{default}]: ").strip()
            if text == "":
                return default
            try:
                port = int(text)
            except ValueError:
                print("Port must be an integer")
                continue
            if 1 <= port <= 65535:
                return port
            print("Port must be from 1 to 65535")

class ServerMenu:
    def __init__(self, server, logger):
        self.server = server
        self.logger = logger

    def print_menu(self):
        print()
        print("(1) - show sensors")
        print("(2) - console logs on/off")
        print("(3) - don't ACK x DATA messages of a sensor")
        print("(0) - exit")
        print("(m) - show this menu")

    def run(self):
        self.print_menu()
        while True:
            choice = input("Choice (m - menu): ").strip()
            if choice in ("m", ""):
                self.print_menu()
            elif choice == "1":
                self.show_sensors()
            elif choice == "2":
                self.toggle_console()
            elif choice == "3":
                self.suppress_acks()
            elif choice == "0":
                break
            else:
                print("Unknown choice")

    def show_sensors(self):
        with self.server.lock:
            sessions = list(self.server.sessions.values())
        if not sessions:
            print("No registered sensors")
        for session in sessions:
            print(f"{session.sensor_id}  {session.sensor_type}  {session.state} {session.address[0]}:{session.address[1]}  token {session.token}")

    def toggle_console(self):
        self.logger.console = not self.logger.console
        print(f"Console logs: {'on' if self.logger.console else 'off'}")

    # UAT 5: asks for sensor ID and x, then the next x DATA of this sensor get no ACK
    def suppress_acks(self):
        sensor_id = input("Sensor ID (e.g. T-01): ").strip().upper()
        try:
            count = int(input("How many DATA messages not to ACK (x): "))
        except ValueError:
            print("x must be an integer")
            return
        if count < 1:
            print("x must be at least 1")
            return
        with self.server.lock:
            session = self.server.sessions.get(sensor_id)
            if session is not None:
                session.suppress_acks = count
        if session is None:
            print(f"No registered sensor {sensor_id}")
            return
        self.logger.system("NOTICE", SOURCE, f"{sensor_id}: next {count} DATA messages will not be ACKed")
        print(f"{sensor_id}: next {count} DATA messages will not be ACKed")


# asks again if the port is busy
def create_server(logger):
    while True:
        ip = AddressInput.ask_ip("Server IP", SERVER_IP)
        port = AddressInput.ask_port("Server port", SERVER_PORT)
        try:
            server = Server(ip, port, logger)
        except OSError as error:
            logger.system("ERROR", SOURCE, f"Cannot bind {ip}:{port}: {error}")
            print(f"Cannot use {ip}:{port} ({error.strerror}), try another IP or port")
            continue
        print(f"Server listening on {ip}:{port}")
        return server

if __name__ == "__main__":
    logger = Logger(LOG_FILE)
    server = None
    try:
        server = create_server(logger)
        server.start()
        ServerMenu(server, logger).run()
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        if server is not None:
            server.quit()