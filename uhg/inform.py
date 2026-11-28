"""UniFi inform packet codec ("TNBU").

Implemented for interoperability with UniFi Network (verified against 10.6.x controllers);
see docs/architecture.md#2-the-inform-protocol.

Wire format (big-endian):

    0   4  magic 0x544E4255 "TNBU"
    4   4  packet version (0)
    8   6  device MAC
    14  2  flags   1=encrypted 2=zlib 4=snappy 8=AES-GCM
    16 16  IV
    32  4  data version (1)
    36  4  payload length
    40  n  payload

Encryption:
  * CBC: AES-128-CBC, PKCS#7, key = bytes.fromhex(authkey), IV = header IV.
  * GCM: AES-128-GCM, nonce = the full 16-byte header IV, 128-bit tag appended
    to the ciphertext, AAD = the 40-byte header (with payload length = len(ct+tag)).
Compression (applied before encryption): zlib (flag 2) or snappy (flag 4).
"""
from __future__ import annotations

import os
import struct
import zlib
from dataclasses import dataclass

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = 0x544E4255
DEFAULT_AUTHKEY = "ba86f2bbe107c7c57eb5f2690775c712"
HEADER = struct.Struct(">II6sH16sII")
assert HEADER.size == 40

FLAG_ENCRYPTED = 1
FLAG_ZLIB = 2
FLAG_SNAPPY = 4
FLAG_GCM = 8


class InformError(Exception):
    pass


@dataclass
class Packet:
    mac: bytes
    flags: int
    iv: bytes
    payload: bytes          # plaintext, decompressed
    version: int = 0
    data_version: int = 1


def mac_bytes(mac: str) -> bytes:
    b = bytes.fromhex(mac.replace(":", "").replace("-", ""))
    if len(b) != 6:
        raise ValueError(f"bad MAC {mac!r}")
    return b


def _header(mac: bytes, flags: int, iv: bytes, length: int, version: int = 0, data_version: int = 1) -> bytes:
    return HEADER.pack(MAGIC, version, mac, flags, iv, data_version, length)


def encode(payload: bytes, mac: str | bytes, authkey: str = DEFAULT_AUTHKEY, *, gcm: bool = True,
           compress: bool = True, iv: bytes | None = None) -> bytes:
    """Build an encrypted inform packet."""
    mac_b = mac if isinstance(mac, bytes) else mac_bytes(mac)
    key = bytes.fromhex(authkey)
    iv = iv or os.urandom(16)
    flags = FLAG_ENCRYPTED
    data = payload
    if compress:
        data = zlib.compress(data)
        flags |= FLAG_ZLIB
    if gcm:
        flags |= FLAG_GCM
        length = len(data) + 16
        aad = _header(mac_b, flags, iv, length)
        # cryptography's AESGCM accepts any nonce length >= 8; Ubiquiti uses all 16 bytes.
        ct = AESGCM(key).encrypt(iv, data, aad)
        return aad + ct
    padder = padding.PKCS7(128).padder()
    data = padder.update(data) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ct = enc.update(data) + enc.finalize()
    return _header(mac_b, flags, iv, len(ct)) + ct


def parse_header(buf: bytes) -> tuple[int, bytes, int, bytes, int, int]:
    if len(buf) < 40:
        raise InformError("short packet")
    magic, version, mac, flags, iv, dver, length = HEADER.unpack_from(buf)
    if magic != MAGIC:
        raise InformError("bad magic")
    if length > len(buf) - 40:
        raise InformError("bad length")
    return version, mac, flags, iv, dver, length


def decode(buf: bytes, authkey: str = DEFAULT_AUTHKEY) -> Packet:
    version, mac, flags, iv, dver, length = parse_header(buf)
    body = buf[40:40 + length]
    key = bytes.fromhex(authkey)
    if flags & FLAG_ENCRYPTED:
        if flags & FLAG_GCM:
            try:
                data = AESGCM(key).decrypt(iv, body, buf[:40])
            except Exception as e:  # InvalidTag
                raise InformError("GCM decrypt failed (wrong key?)") from e
        else:
            dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
            data = dec.update(body) + dec.finalize()
            try:
                unpad = padding.PKCS7(128).unpadder()
                data = unpad.update(data) + unpad.finalize()
            except ValueError as e:
                raise InformError("CBC padding error (wrong key?)") from e
    else:
        data = body
    if flags & FLAG_ZLIB:
        data = zlib.decompress(data)
    elif flags & FLAG_SNAPPY:
        raise InformError("snappy payloads not supported")
    return Packet(mac=mac, flags=flags, iv=iv, payload=data, version=version, data_version=dver)
