"""Daemon-owned approval callback server authenticated with SO_PEERCRED."""
from __future__ import annotations

import os
import pwd
import socket
import socketserver
import struct
from pathlib import Path

from .approvals import RuntimeApprovalService
from .control_protocol import ControlRequest, failure, receive_frame, send_frame, success
from .sqlite import SQLiteRepository
from .history import HistoryService


def _assert_execution_fence(repository: SQLiteRepository, worker_id: str, execution_id: object) -> None:
    """Reject late runtime messages when an M07 lease protects the execution."""
    protected = repository.query_one("""SELECT l.id,l.status,l.generation,c.generation current_generation
        FROM agent_execution_leases l JOIN agent_fencing_counters c ON c.agent_id=l.agent_id
        WHERE l.provider_execution_id=?""", (execution_id,))
    if protected and (protected["status"] != "ACTIVE" or
                      int(protected["generation"]) != int(protected["current_generation"])):
        raise PermissionError("generación de ejecución obsoleta")
    if protected:
        owner = repository.query_one("SELECT worker_id FROM agent_execution_leases WHERE id=?", (protected["id"],))
        if not owner or owner["worker_id"] != worker_id:
            raise PermissionError("worker no autorizado por el lease")


class RuntimeApprovalHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        connection: socket.socket = self.request; request_id = None
        try:
            raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            _pid, uid, _gid = struct.unpack("3i", raw)
            username = pwd.getpwuid(uid).pw_name
            request = ControlRequest.from_payload(receive_frame(connection)); request_id = request.request_id
            repository = SQLiteRepository(self.server.database_path)
            try:
                identity = repository.query_one("SELECT worker_id FROM worker_runtime_identities WHERE unix_user=?", (username,))
                if not identity: raise PermissionError("identidad de runtime no autorizada")
                worker_id = str(identity["worker_id"])
                if request.operation == "approval.register":
                    _assert_execution_fence(repository, worker_id, request.arguments.get("execution_id"))
                    result = RuntimeApprovalService(repository).register(worker_id, request.arguments)
                    turn = repository.query_one("SELECT id FROM agent_conversation_turns WHERE execution_id=? AND worker_id=?",
                                                (request.arguments.get("execution_id"),worker_id))
                    if turn:
                        HistoryService(repository).append(str(turn["id"]),"APPROVAL_REQUESTED","PROVIDER",
                            {"kind":request.arguments.get("kind"),"summary":request.arguments.get("summary")},
                            deduplication_key="approval:"+str(result["id"])+":requested")
                elif request.operation == "approval.claim":
                    if set(request.arguments) != {"approval_id"}: raise ValueError("argumentos no válidos")
                    result = RuntimeApprovalService(repository).claim(worker_id, str(request.arguments["approval_id"]))
                elif request.operation == "approval.confirm":
                    if set(request.arguments) != {"approval_id", "delivered", "diagnostic"}: raise ValueError("argumentos no válidos")
                    result = RuntimeApprovalService(repository).confirm(worker_id, str(request.arguments["approval_id"]),
                        bool(request.arguments["delivered"]), request.arguments["diagnostic"])
                    approval=repository.query_one("SELECT execution_id,status,decision FROM runtime_approval_requests WHERE id=? AND worker_id=?",
                                                  (request.arguments["approval_id"],worker_id))
                    if approval:
                        turn=repository.query_one("SELECT id FROM agent_conversation_turns WHERE execution_id=? AND worker_id=?",
                                                  (approval["execution_id"],worker_id))
                        if turn:
                            HistoryService(repository).append(str(turn["id"]),"APPROVAL_DECIDED","VIBECODER",
                                {"status":approval["status"],"decision":approval["decision"]},
                                deduplication_key="approval:"+str(request.arguments["approval_id"])+":decided")
                elif request.operation == "history.append":
                    if set(request.arguments)!={"turn_id","event","deduplication_key"} or not isinstance(request.arguments.get("event"),dict):
                        raise ValueError("evento histórico inválido")
                    turn=repository.query_one("""SELECT t.id FROM agent_conversation_turns t
                        JOIN provider_executions e ON e.id=t.execution_id
                        WHERE t.id=? AND t.worker_id=? AND e.worker_id=? AND e.state='RUNNING'""",
                        (request.arguments["turn_id"],worker_id,worker_id))
                    if not turn: raise PermissionError("turno no autorizado para este worker")
                    execution = repository.query_one("SELECT execution_id FROM agent_conversation_turns WHERE id=?", (turn["id"],))
                    _assert_execution_fence(repository, worker_id, execution["execution_id"] if execution else None)
                    event=request.arguments["event"]; event_type=str(event.get("type","UNKNOWN_EVENT"))
                    if event_type=="METRICS":
                        raw=event.get("payload",{}); result=HistoryService(repository).metrics(str(turn["id"]),{
                            "input_tokens":raw.get("inputTokens"),"output_tokens":raw.get("outputTokens"),
                            "cached_input_tokens":raw.get("cachedInputTokens"),"reasoning_tokens":raw.get("reasoningTokens"),
                            "total_tokens":raw.get("totalTokens")})
                    else:
                        result=HistoryService(repository).append(str(turn["id"]),event_type,"PROVIDER",
                            event.get("payload",{}),provider_event_type=str(event.get("provider_event_type","")),
                            deduplication_key=str(request.arguments["deduplication_key"]))
                else: raise ValueError("operación runtime no permitida")
            finally: repository.close()
            response = success(request.request_id, result)
        except Exception as exc:
            response = failure(request_id, type(exc).__name__, "solicitud de aprobación rechazada")
        try: send_frame(connection, response)
        except OSError: pass


class RuntimeApprovalServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, socket_path: Path, database_path: Path):
        self.database_path = database_path
        super().__init__(str(socket_path), RuntimeApprovalHandler)
