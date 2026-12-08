"""이 PC에 연결된 기관망 IPv4 후보를 읽는다."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

from .peer_transport import validate_endpoint


_WINDOWS_NETWORKS = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$ips = @(Get-NetIPAddress -AddressFamily IPv4 -AddressState Preferred | Where-Object { -not $_.SkipAsSource })
$routed = @(Get-NetRoute -AddressFamily IPv4 -PolicyStore ActiveStore | Where-Object { $_.NextHop -ne '0.0.0.0' } | ForEach-Object InterfaceIndex)
$rows = @(foreach ($adapter in @(Get-NetAdapter | Where-Object Status -eq 'Up' | Sort-Object InterfaceIndex)) {
    $index = $adapter.InterfaceIndex
    [pscustomobject]@{
        interface = [string]$adapter.Name
        type = [int]$adapter.InterfaceType
        physical = [bool]$adapter.HardwareInterface
        routed = $index -in $routed
        tether = [string]$adapter.InterfaceDescription -match 'Remote\s+NDIS|Apple Mobile Device Ethernet|USB Tether'
        addresses = @($ips | Where-Object InterfaceIndex -eq $index | ForEach-Object IPAddress)
    }
})
ConvertTo-Json -InputObject $rows -Compress -Depth 3
"""


def address_choices(records):
    choices = {}
    for item in records:
        # 닫힌 기관망의 실제 유·무선 장치는 기본 게이트웨이가 없어도 사용할 수 있다.
        physical_lan = item["physical"] and item["type"] in (6, 71)
        if item.get("tether") or not (physical_lan or item["routed"] or item["type"] in (23, 131)):
            continue
        for value in item["addresses"]:
            try:
                host, _ = validate_endpoint(value, 8876)
            except ValueError:
                continue
            if not host.startswith("127."):
                choices.setdefault(host, {"host": host, "interface": item["interface"]})
    return list(choices.values())


def local_addresses():
    if os.name != "nt":
        return []
    try:
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_NETWORKS],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=True,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        return address_choices(json.loads(result.stdout.decode("utf-8-sig")))
    except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError):
        return []
