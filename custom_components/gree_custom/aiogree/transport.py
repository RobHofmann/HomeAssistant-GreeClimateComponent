"""Handles network connections."""

from abc import ABC, abstractmethod
from collections import defaultdict
from collections.abc import Callable
import json
import logging
from typing import Any, NamedTuple

from .cipher import CipherBase, EncryptionVersion, get_cipher
from .errors import GreeBindingError
from .helpers import gree_decrypt_pack, gree_encrypt_pack

_LOGGER = logging.getLogger(__name__)

# The pack commands a reply can be checked against, with the list in the
# request pack that the device echoes in its reply. These are the values of
# GreeCommand.GET_STATE and GreeCommand.SET_STATE in api.py, which imports this
# module, so the enum cannot be imported here.
_ECHOED_LISTS: dict[str, str] = {"status": "cols", "cmd": "opt"}
# The reply type of each of those commands. A reply of any other type is a
# copy of the reply to another request: a late command reply while the status
# read that follows the command waits, or a late bind reply ("bindok") while
# the first status request after the bind waits.
_REPLY_TYPES: dict[str, str] = {"status": "dat", "cmd": "res"}


def make_reply_check(pack: Any, cipher: CipherBase) -> Callable[[str], bool] | None:
    """Build a check that tells whether a raw reply belongs to this request pack.

    The Gree cloud can send one response two or three times. A late copy of the
    reply to the previous request then arrives while the next one waits. The
    check says a reply is a copy in three cases:

    - It has a string "t" that is not the reply type of this request: a status
      request expects "dat" and a command expects "res".
    - Only the generic key of the cipher's version opens it, and its "t" is not
      the expected type. That is a bind reply, such as "bindok", because a bind
      reply is encrypted with the generic key and not with the session key.
    - Its cols (status) or opt (command) name an item this request did not ask
      for. A status reply echoes the requested cols and a command reply echoes
      the requested opt.

    A device may answer fewer columns than asked, or none, so a subset is a
    valid reply. The check only says False on that positive evidence. A reply
    pack without "t" or without the list, a reply that no key opens, or any
    other error counts as a match, so the normal error handling runs on it.

    Returns None when the pack is not a status or command pack.
    """
    if not isinstance(pack, dict):
        return None

    command = pack.get("t")
    if not isinstance(command, str) or command not in _ECHOED_LISTS:
        return None
    field = _ECHOED_LISTS[command]

    requested = pack.get(field)
    if not isinstance(requested, list):
        return None

    asked = {str(item) for item in requested}
    expected_type = _REPLY_TYPES[command]
    # The key every unit uses before the bind, so also for the bind reply.
    generic_cipher = get_cipher(cipher.version)

    def is_other_type(reply_pack: dict[str, Any]) -> bool:
        reply_type = reply_pack.get("t")
        return isinstance(reply_type, str) and reply_type != expected_type

    def is_reply(raw_response: str) -> bool:
        reply_pack = _open_reply_pack(raw_response, cipher)
        if reply_pack is None:
            # A reply that only the generic key opens is a bind reply, so a
            # copy when its type is not the expected one. Anything else goes
            # to the normal error handling, such as a reply under a new key.
            generic_pack = _open_reply_pack(raw_response, generic_cipher)
            return not (isinstance(generic_pack, dict) and is_other_type(generic_pack))

        if not isinstance(reply_pack, dict):
            return True
        if is_other_type(reply_pack):
            return False

        answered = reply_pack.get(field)
        if not isinstance(answered, list):
            return True
        return {str(item) for item in answered} <= asked

    return is_reply


def _open_reply_pack(raw_response: str, cipher: CipherBase) -> Any:
    """Return the decrypted pack of a raw reply, or None if the cipher cannot open it."""
    try:
        return gree_decrypt_pack(json.loads(raw_response), cipher).get("pack")
    except Exception:  # noqa: BLE001
        return None


class BindingInfo(NamedTuple):
    """Combination of key and encryption version from a binding procedure."""

    encryption_key: str
    encryption_version: EncryptionVersion
    cipher: CipherBase


class GreeBaseTransport(ABC):
    """Base transport interface."""

    batch_support: bool = False
    # A bind that fails with the given version tries V1 and V2 in turn.
    bind_fallback: bool = True
    # The transport can deliver a late copy of an earlier reply that the reply
    # check of make_reply_check cannot tell apart from the real reply.
    repeats_replies: bool = False
    # The transport delivers the status a device sends on its own, without a
    # request. Without it only the answers to a poll arrive.
    pushes_status: bool = False

    def __init__(self) -> None:
        """Init transport."""
        self._listeners: dict[str, set[Callable[[str, dict], None]]] = defaultdict(set)
        self.connections: dict[str, list[str]] = {}
        self.bound_controllers: dict[str, BindingInfo] = {}

    #
    # Connection
    #

    @abstractmethod
    async def connect(self) -> None:
        """Establish connection to endpoint."""

    @abstractmethod
    async def disconnect(self) -> None:
        """Terminate connection to endpoint."""

    @abstractmethod
    async def _subscribe(self, mac_controller: str) -> None:
        """Subscribe the transport to a device."""

    @abstractmethod
    async def _unsubscribe(self, mac_controller: str) -> None:
        """Unsubscribe the transport from a device."""

    #
    # Requests
    #

    def add_listener(
        self, target_mac: str, listener: Callable[[str, dict], None]
    ) -> None:
        """Register a listener for messages for a given device. Callback has the message type and data."""
        self._listeners[target_mac].add(listener)

    def remove_listener(
        self, target_mac: str, listener: Callable[[str, dict], None]
    ) -> None:
        """Unregister a listener for messages for a given device. Callback has the message type and data."""
        listeners = self._listeners.get(target_mac)
        if listeners is None:
            return

        listeners.discard(listener)

        if not listeners:
            del self._listeners[target_mac]

    async def request_json(
        self,
        mac_controller: str,
        payload: dict[str, Any],
        cipher: CipherBase,
        max_attempts: int | None = None,
        timeout: float | None = None,
        mac_device: str | None = None,
    ) -> dict[str, Any]:
        """Send and receive a JSON payload.

        mac_device is the device the request is for. A transport that shares
        one connection between devices uses it to match the response.
        """

        requests: list[dict[str, Any]]

        pack = payload.get("pack")
        if (
            pack
            and not self.batch_support
            and pack.get("t") == "cmd"
            and len(pack.get("opt", [])) > 1
        ):
            requests = []

            for opt, value in zip(pack["opt"], pack["p"], strict=True):
                request = payload.copy()
                request["pack"] = {
                    **pack,
                    "opt": [opt],
                    "p": [value],
                }
                requests.append(request)
        else:
            requests = [payload]

        responses: list[dict[str, Any]] = []

        for request in requests:
            # Built from the plain pack: the encryption below replaces it.
            is_reply = make_reply_check(request.get("pack"), cipher)
            request = gree_encrypt_pack(request, cipher)

            raw_request = json.dumps(request)
            raw_response = await self.request(
                mac_controller,
                raw_request,
                max_attempts,
                timeout,
                mac_device=mac_device,
                is_reply=is_reply,
            )

            response = json.loads(raw_response)
            response = gree_decrypt_pack(response, cipher)

            responses.append(response)

        if len(responses) == 1:
            return responses[0]

        # Merge responses
        merged = responses[-1].copy()
        merged_pack: dict[str, Any] = {}

        for response in responses:
            pack = response.get("pack")
            if not isinstance(pack, dict):
                continue

            for key, value in pack.items():
                if isinstance(value, list):
                    merged_pack.setdefault(key, []).extend(value)
                else:
                    merged_pack[key] = value

        if merged_pack:
            merged["pack"] = merged_pack
        else:
            merged.pop("pack", None)

        return merged

    @abstractmethod
    async def request(
        self,
        mac_controller: str,
        json_str: str,
        max_attempts: int | None = None,
        timeout: float | None = None,
        mac_device: str | None = None,
        is_reply: Callable[[str], bool] | None = None,
    ) -> str:
        """Send raw bytes and return the response.

        max_attempts and timeout override the transport's own retry count and
        reply timeout for this one request. mac_device is the device the
        request is for, None for the controller itself. is_reply tells whether
        a raw response belongs to this request. A transport that can receive
        a reply meant for another request uses both; the others ignore them.
        """

    #
    # Binding
    #
    async def add_device(
        self,
        mac_addr: str,
        mac_addr_controller: str,
        listener: Callable[[str, dict], None] | None = None,
    ) -> None:
        """Add a device to the transport."""
        if not mac_addr or not bool(mac_addr.strip()):
            raise GreeBindingError("No device MAC provided")

        if not mac_addr_controller or not bool(mac_addr_controller.strip()):
            raise GreeBindingError("No controller MAC provided")

        if mac_addr_controller not in self.bound_controllers:
            await self._subscribe(mac_addr_controller)

        self._add_connected_device(mac_addr_controller, mac_addr)

        if listener:
            self.add_listener(mac_addr, listener)

    async def remove_device(
        self,
        mac_addr: str,
        mac_addr_controller: str,
        listener: Callable[[str, dict], None] | None = None,
    ) -> None:
        """Remove a device from the transport."""
        if not mac_addr or not bool(mac_addr.strip()):
            raise GreeBindingError("No device MAC provided")

        if not mac_addr_controller or not bool(mac_addr_controller.strip()):
            raise GreeBindingError("No controller MAC provided")

        if listener:
            self.remove_listener(mac_addr, listener)

        self._remove_connected_device(mac_addr_controller, mac_addr)

        if mac_addr_controller not in self.bound_controllers:
            await self._unsubscribe(mac_addr_controller)

    def _add_connected_device(self, mac_addr_controller: str, mac_addr: str) -> None:
        if mac_addr_controller not in self.connections:
            self.connections[mac_addr_controller] = []

        if mac_addr not in self.connections[mac_addr_controller]:
            self.connections[mac_addr_controller].append(mac_addr)

    def _remove_connected_device(self, mac_addr_controller: str, mac_addr: str) -> None:
        if mac_addr_controller not in self.connections:
            return

        if mac_addr in (conn := self.connections.get(mac_addr_controller, [])):
            conn.remove(mac_addr)

        if len(conn) == 0:
            self.connections.pop(mac_addr_controller, None)
            self.bound_controllers.pop(mac_addr_controller, None)

    def get_controller_connected_devices(self, mac_addr_controller: str) -> list[str]:
        """Has the controller any connected devices on this transport."""
        return self.connections.get(mac_addr_controller, [])

    def get_controller_binding_info(
        self, mac_addr_controller: str
    ) -> BindingInfo | None:
        """Retrieve the Binding Info associated to a controller."""
        return self.bound_controllers.get(mac_addr_controller, None)

    def set_controller_binding_info(
        self, mac_controller: str, binding_info: BindingInfo | None
    ) -> None:
        """Set the state of a controller to bound in this transport."""

        if binding_info is None and mac_controller in self.bound_controllers:
            self.bound_controllers.pop(mac_controller, None)
        elif binding_info is not None:
            self.bound_controllers[mac_controller] = binding_info
