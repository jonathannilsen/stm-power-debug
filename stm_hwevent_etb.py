#!/usr/bin/env python3
"""
Copyright (c) 2025 Nordic Semiconductor ASA
SPDX-License-Identifier: LicenseRef-Nordic-5-Clause
"""

from __future__ import annotations

import argparse
import ctypes as c
import enum
import logging
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from contextlib import contextmanager, suppress
from datetime import datetime
from enum import Enum
from textwrap import dedent, indent
from time import perf_counter, sleep
from typing import NamedTuple

try:
    import pylink
    from pylink.registers import (
        SelectRegisterBits,
        ControlStatusRegisterFlags,
        ControlStatusRegisterBits,
    )
except ImportError:
    sys.exit("Missing dependency 'pylink-square'")


def _init_logger(name: str) -> logging.Logger:
    formatter = logging.Formatter("{message}", style="{")
    handler = logging.StreamHandler()
    handler.setFormatter(formatter)
    logger = logging.getLogger(name)
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)

    return logger


log = _init_logger("stm-etb")


def main() -> None:
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=indent(
            dedent(
                """\
            Install the following dependencies before running:

            > pip install pylink-square plotly
            > nrfutil install trace

            The sequence performed by the script is:

            * (With --tdd-setup): Enables TDD and configures for STM HWEVENT -> ETB tracing.
            * (With --record): Starts ETB recording and waits either for a given duration or until
              it is full. Events are decoded using 'nrfutil trace stm̈́'.
            * (With --plot): Plots the decoded events in a basic diagram.
            * (With --tdd-teardown): Disables the TDD.

            By default the script enables all STM HW events, which can fill up the ETB quickly.
            The --pd/--power-domain argument can be used to limit the traced events based on power
            domain.

            The --record-start-only or --record-stop-only can be used together with --record
            to either only start or stop the trace.

            It is also possible to store either the raw ETB data or decoded events in a file
            using --out-bin or --out-csv respectively.

            Example usage
            -------------

            Record the application active domain for 30 seconds and plot the events:

            python stm_hwevent_etb.py \\
            --tdd-setup \\
            --record \\
            --record-duration 30 \\
            --pd application-fast-active \\
            --tdd-teardown \\
            --plot

            Record the application and radio domain events to a file:

            python stm_hwevent_etb.py \\
            --tdd-setup \\
            --record \\
            --record-duration 30 \\
            --pd application-fast-active \\
            --pd radiocore-active \\
            --pd radiocore-fast-active \\
            --tdd-teardown \\
            --out-csv my_events.csv

            Plot the events read from a file:

            python stm_hwevent_etb.py \\
            --in-csv my_events.csv \\
            --pd application-fast-active \\
            --pd radiocore-active \\
            --pd radiocore-fast-active \\
            --plot

            Limitations
            -----------
            This script is intended as a proof of concept and is not a very robust tool.

            Note that data before the first Coresight sync frame is discarded by the trace decoder.
            If there are few events being produced this could mean that no events are decoded
            even though there was data read.
            """
            ),
            "    ",
        ),
    )
    jlink_group = parser.add_argument_group("J-Link options")
    jlink_group.add_argument(
        "--dev-id",
        default="",
        help="J-Link serial number. Auto-detected if not provided.",
    )
    jlink_group.add_argument(
        "--jlink-dll",
        help="J-Link dynamic library path. Auto-detected if not provided.",
    )

    trace_group = parser.add_argument_group("TDD options")

    trace_group.add_argument(
        "--tdd-setup",
        action="store_true",
        default=False,
        help="Power and configure the Trace and Debug domain before starting the trace.",
    )
    trace_group.add_argument(
        "--tdd-teardown",
        action="store_true",
        default=False,
        help="Power down the Trace and Debug domain after doing the trace.",
    )

    input_group = parser.add_argument_group("Input options")
    input_in_group = input_group.add_mutually_exclusive_group()
    input_in_group.add_argument(
        "--record", action="store_true", default=False, help="Read binary trace from the ETB"
    )
    input_in_group.add_argument(
        "--in-bin",
        type=argparse.FileType("rb"),
        help="Path to a binary file containing raw trace output.",
    )
    input_in_group.add_argument(
        "--in-csv",
        type=argparse.FileType("r", encoding="utf-8"),
        help="Path to a CSV file containing decoded hardware event trace output.",
    )

    record_group = parser.add_argument_group("Record options")
    record_group.add_argument(
        "--record-duration",
        type=float,
        default=float("inf"),
        help=(
            "Seconds to wait for the ETB to be full, for example 10.0 for 10 seconds. "
            "Only used with --record."
        ),
    )
    record_mutex_group = record_group.add_mutually_exclusive_group()
    record_mutex_group.add_argument(
        "--record-start-only",
        action="store_true",
        default=False,
        help="Start tracing to the ETB and exit, instead of waiting for completion.",
    )
    trace_group.add_argument(
        "--record-stop-only",
        action="store_true",
        default=False,
        help="Do not start tracing to the ETB, only wait for a previous trace to complete.",
    )

    output_group = parser.add_argument_group("Output options")
    output_group.add_argument(
        "--out-bin", type=argparse.FileType("wb"), help="Path to write raw binary trace data to."
    )
    output_group.add_argument(
        "--out-csv",
        type=argparse.FileType("w"),
        default=sys.stdout,
        help="Path to write decoded hardware event trace output to.",
    )
    output_group.add_argument(
        "--plot",
        action="store_true",
        default=False,
        help="Plot the traced hardware events.",
    )

    filter_group = parser.add_argument_group("Filter options")
    filter_group.add_argument(
        "--pd",
        "--power-domain",
        action="append",
        choices=[d.value for d in PowerDomain],
        help=(
            "Only trace/plot the given power domain. "
            "Can be given multiple times. "
            "If not provided, all supported power domains are traced"
        ),
    )

    args = parser.parse_args()

    if args.plot:
        try:
            import plotly
        except ImportError:
            sys.exit("Missing dependency 'plotly'")

        import plotly.graph_objects as go
        from plotly.subplots import make_subplots

    if args.jlink_dll:
        jlink_lib = pylink.Library(args.jlink_dll)
    else:
        jlink_lib = None

    jlink = pylink.JLink(lib=jlink_lib)

    dev_id = args.dev_id
    if not dev_id:
        connected_devices = [str(info.SerialNumber) for info in jlink.connected_emulators()]
        if len(connected_devices) == 0:
            sys.exit("No J-Link devices are connected")
        elif len(connected_devices) == 1 and not dev_id:
            dev_id = connected_devices[0]
        elif dev_id not in connected_devices:
            raise sys.exit(
                f"Unknown J-Link serial number. Choose from: {', '.join(connected_devices)}"
            )

    if args.pd:
        enabled_domains = [PowerDomain(pd) for pd in args.pd]
    else:
        enabled_domains = list(PowerDomain)

    if args.tdd_setup:
        hwevent_bits = 0
        for evt_bit, event in ID_TO_EVENT.items():
            if event.domain in enabled_domains:
                hwevent_bits |= 1 << evt_bit

        log.info("-- Powering and configuring TDD")
        with pylink.JLink(lib=jlink_lib, serial_no=dev_id) as jlink:
            init_jlink(jlink, ap_id=APP_AP_ID, connect=True)

            ipc = IronSideCall(jlink)

            with ipc.block_firmware_ipc():
                tdd_configure(ipc, TddConfig.ON_DEFAULT)

            cs_ap = MemAp(jlink, CORESIGHT_AP_ID)
            cs = Coresight(cs_ap)

            ATBFUNNEL210_STM_ENS_MASK = 1 << 2
            ATBREPLICATOR_IDFILTER_FORWARD_STM = 1 << (0x40 >> 4)

            cs.tsgen.configure()
            cs.atbfunnel210.configure(ATBFUNNEL210_STM_ENS_MASK, hold_time=1)
            cs.atbreplicator210.configure(
                ATBREPLICATOR_IDFILTER_FORWARD_STM,
                ch0_allow=True,
                ch1_allow=False,
            )
            cs.stm.configure(hw_events=hwevent_bits)

    data = bytearray()
    events = []

    if args.record:
        log.info("-- Starting ETB trace")

        with pylink.JLink(lib=jlink_lib, serial_no=dev_id) as jlink:
            init_jlink(jlink)

            ctrl_stat = ControlStatusRegisterFlags()
            ctrl_stat.value = jlink.coresight_read(reg_index_get(DP_REG_CTRL_STAT), ap=False)
            ctrl_stat.CSYSPWRUPREQ = 0

            log.debug("Setting CTRL/STAT:")
            for name, *_ in ControlStatusRegisterBits._fields_:
                log.debug(f"  {name} : {getattr(ctrl_stat, name)}")

            jlink.coresight_write(reg_index_get(DP_REG_CTRL_STAT), ctrl_stat.value, ap=False)

            cs_ap = MemAp(jlink, CORESIGHT_AP_ID)
            cs = Coresight(cs_ap)

            t_start = perf_counter()

            if not args.record_stop_only:
                cs.etb.configure()
                cs.etb.start()
                log.info("Started STM -> ETB trace")

            if not args.record_start_only:
                log.info("-- Monitoring ETB trace")
                with suppress(KeyboardInterrupt):
                    while (perf_counter() - t_start) < args.record_duration:
                        if cs.etb.full:
                            log.info("ETB buffer full")
                            break
                        sleep(0.005)

                log.info("-- Stopping ETB trace")

                cs.etb.stop()
                data.extend(cs.etb.readall())

    elif args.in_bin:
        data.extend(args.in_bin.read())

    if (args.record and not args.record_start_only) or args.in_bin:
        log.debug(f"Read {len(data)} bytes")
        for i in range(0, len(data), 16):
            log.debug(data[i : i + 16].hex(" ", 2))

        if data:
            if args.out_bin:
                bin_trace_file = args.out_bin
            else:
                bin_trace_file = tempfile.NamedTemporaryFile("wb", buffering=0, delete=False)

            bin_trace_file.write(data)
            bin_trace_file.close()

            try:
                proc = subprocess.run(
                    [
                        "nrfutil",
                        "trace",
                        "stm",
                        "--input-file",
                        bin_trace_file.name,
                        "--stdout",
                        "ascii",
                    ],
                    text=True,
                    capture_output=True,
                    check=True,
                )
            except subprocess.CalledProcessError as err:
                log.error(err.stderr)
                sys.exit("Failed to decode ETB trace")

            log_lines = proc.stdout.splitlines()

            for line in log_lines:
                evt_match = re.match(TRACE_STRING_PATTERN, line)
                if evt_match is None:
                    log.debug(f"skip: {line}")
                    continue
                evt_num = int(evt_match["evt"])
                try:
                    event = ID_TO_EVENT[evt_num]
                except LookupError:
                    log.error(f"Unknown event {evt_num}")
                    continue

                timestamp = evt_match["ts"]
                events.append((timestamp, event))

            log.info(
                f"Read {len(events)} events ({len(data)} B, "
                f"~{len(data) // len(events) if events else 0} B/evt)"
            )

    elif args.in_csv:
        for line in args.in_csv.readlines():
            timestamp, event_domain_name, event_state = line.split(",")
            events.append((timestamp, HwEvent(PowerDomain[event_domain_name], int(event_state))))

    if args.out_csv:
        for timestamp, event in events:
            conv = f"{timestamp},{event.domain.name},{int(event.state)}"
            print(conv, file=args.out_csv)

    if args.tdd_teardown:
        log.info("-- Disabling TDD")
        with pylink.JLink(lib=jlink_lib, serial_no=dev_id) as jlink:
            init_jlink(jlink, ap_id=APP_AP_ID, connect=True)

            ipc = IronSideCall(jlink)

            with ipc.block_firmware_ipc():
                tdd_configure(ipc, TddConfig.OFF)

    if args.plot:
        import plotly.graph_objects as go
        from plotly.subplots import make_subplots

        enabled_domains_str = [domain.name for domain in enabled_domains]
        parsed_events = [
            (datetime.strptime(ts, "%H:%M:%S.%f"), event.domain.name, event.state)
            for ts, event in events
        ]

        fig = make_subplots(
            rows=len(enabled_domains_str),
            cols=1,
            shared_xaxes=True,
            subplot_titles=enabled_domains_str,
        )

        for i, domain in enumerate(enabled_domains_str, start=1):
            timestamps = [ts for ts, d, _ in parsed_events if d == domain]
            states = [state for _, d, state in parsed_events if d == domain]

            fig.add_trace(
                go.Scatter(
                    x=timestamps,
                    y=states,
                    mode="lines+markers",
                    line_shape="hv",
                    name=domain,
                ),
                row=i,
                col=1,
            )

        fig.update_layout(
            height=300 * len(enabled_domains_str),
            title_text="Power Domain Transitions",
        )

        fig.show()


class PowerDomain(enum.Enum):
    SECURE_FAST_ACTIVE = "secure-fast-active"
    APPLICATION_FAST_ACTIVE = "application-fast-active"
    RADIOCORE_ACTIVE = "radiocore-active"
    RADIOCORE_FAST_ACTIVE = "radiocore-fast-active"
    GLOBAL_LOW_LEAKAGE = "global-low-leakage"
    GLOBAL_HIGH_SPEED_0 = "global-high-speed-0"
    GLOBAL_HIGH_SPEED_1 = "global-high-speed-1"


class HwEvent(NamedTuple):
    domain: PowerDomain
    state: int


ID_TO_EVENT = {
    # Secure domain, fast active power domain started
    4: HwEvent(PowerDomain.SECURE_FAST_ACTIVE, 1),
    # Secure domain, fast active power domain stopped
    5: HwEvent(PowerDomain.SECURE_FAST_ACTIVE, 0),
    # Application core, fast active power domain started
    6: HwEvent(PowerDomain.APPLICATION_FAST_ACTIVE, 1),
    # Application core, fast active power domain stopped
    7: HwEvent(PowerDomain.APPLICATION_FAST_ACTIVE, 0),
    # Radio core, radio active power domain started
    8: HwEvent(PowerDomain.RADIOCORE_ACTIVE, 1),
    # Radio core, radio active power domain stopped
    9: HwEvent(PowerDomain.RADIOCORE_ACTIVE, 0),
    # Radio core, fast active power domain started
    10: HwEvent(PowerDomain.RADIOCORE_FAST_ACTIVE, 1),
    # Radio core, fast active power domain stopped
    11: HwEvent(PowerDomain.RADIOCORE_FAST_ACTIVE, 0),
    # Global domain low leakage power domain started
    26: HwEvent(PowerDomain.GLOBAL_LOW_LEAKAGE, 1),
    # Global domain low leakage power domain stopped
    27: HwEvent(PowerDomain.GLOBAL_LOW_LEAKAGE, 0),
    # Global domain high speed power domain 1 started
    28: HwEvent(PowerDomain.GLOBAL_HIGH_SPEED_1, 1),
    # Global domain high speed power domain 1 stopped
    29: HwEvent(PowerDomain.GLOBAL_HIGH_SPEED_1, 0),
    # Global domain high speed power domain 0 started
    30: HwEvent(PowerDomain.GLOBAL_HIGH_SPEED_0, 1),
    # Global domain high speed power domain 0 stopped
    31: HwEvent(PowerDomain.GLOBAL_HIGH_SPEED_0, 0),
}

EVENT_TO_ID = {event: idx for idx, event in ID_TO_EVENT.items()}

TRACE_STRING_PATTERN = (
    r"\[(?P<ts>[^\]]+)\]"
    r".+event[\s]*"
    r"(?P<evt>[0-9]+)"
)


# AP ID of the Application AP
APP_AP_ID = 0
# AP ID of the CoreSight AP
CORESIGHT_AP_ID = 5

# Address of the DP CTRL/STAT register
DP_REG_CTRL_STAT = 0x4
# Address of the DP SELECT register
DP_REG_SELECT = 0x8


def init_jlink(
    jlink: pylink.JLink,
    ap_id: int | None = None,
    connect: bool = False,
) -> None:
    jlink.set_tif(pylink.enums.JLinkInterfaces.SWD)
    jlink.set_speed(speed=4000)
    jlink.exec_command("EnableLowPowerHandlingMode")
    jlink.coresight_configure()
    if ap_id is not None:
        jlink.exec_command(f"CORESIGHT_SetIndexAHBAPToUse = {ap_id}")
    if connect:
        jlink.connect("Cortex-M33")


class Coresight:
    def __init__(self, mem_ap: MemAp) -> None:
        self.atbfunnel210 = ATBFunnel(base_addr=0xBF04_C000, mem_ap=mem_ap)
        self.atbreplicator210 = ATBReplicator(base_addr=0xBF04_8000, mem_ap=mem_ap)
        self.tsgen = TSGen(base_addr=0xBF04_1000, mem_ap=mem_ap)
        self.etb = ETB(base_addr=0xBF04_4000, mem_ap=mem_ap)
        self.stm = STM(base_addr=0xBF04_2000, mem_ap=mem_ap)


def periph_register_property(offset: int) -> property:
    def get_register(self) -> int:
        self._mem_ap.tar = self._base_addr + offset
        return self._mem_ap.drw

    def set_register(self, val: int) -> None:
        self._mem_ap.tar = self._base_addr + offset
        self._mem_ap.drw = val

    return property(get_register, set_register)


class CoresightPeripheral:
    def __init__(self, mem_ap: MemAp, base_addr: int) -> None:
        self._mem_ap = mem_ap
        self._base_addr = base_addr

    # Lock access register
    lar = periph_register_property(0xFB0)
    # Lock status register
    lsr = periph_register_property(0xFB4)
    # Authentication Status Register
    authstatus = periph_register_property(0xFB8)

    @property
    def has_lock(self) -> bool:
        return bool(self.lsr & 0b001)

    @property
    def locked(self) -> bool:
        return bool(self.lsr & 0b010)

    def unlock(self) -> None:
        if not self.has_lock:
            return
        while self.locked:
            self.lar = 0xC5ACCE55

    def lock(self) -> None:
        if not self.has_lock:
            return
        self.lar = 0


class ATBFunnel(CoresightPeripheral):
    # Control register
    ctrlreg = periph_register_property(0x000)

    def log_state(self) -> None:
        log.info("ATB Funnel state:")
        log.info(f"  CTRLREG: 0x{self.ctrlreg:09_x}")

    def configure(self, enable_set_mask: int, hold_time: int) -> None:
        self.unlock()
        self.ctrlreg = (((hold_time - 1) & 0xF) << 8) | enable_set_mask & 0xFF
        self.lock()


class ATBReplicator(CoresightPeripheral):
    # ID Filter Register 0
    idfilter0 = periph_register_property(0x000)
    # ID Filter Register 1
    idfilter1 = periph_register_property(0x004)

    def log_state(self) -> None:
        log.info("ATB Replicator state:")
        log.info(f"  IDFILTER0: 0x{self.idfilter0:09_x}")
        log.info(f"  IDFILTER1: 0x{self.idfilter1:09_x}")

    def configure(self, filter: int, ch0_allow: bool, ch1_allow: bool) -> None:
        self.unlock()

        ch0_current = self.idfilter0
        if ch0_allow:
            self.idfilter0 = ch0_current & ~filter
        else:
            self.idfilter0 = ch0_current | filter

        ch1_current = self.idfilter1
        if ch1_allow:
            self.idfilter1 = ch1_current & ~filter
        else:
            self.idfilter1 = ch1_current | filter

        self.lock()


# Timestamp clock rate is TDD HSFLL speed / 8
TS_CLOCK_RATE = (320 * 1_000_000) // 8


class TSGen(CoresightPeripheral):
    # Counter Control Register
    cntcr = periph_register_property(0x000)
    # Counter Frequency ID Register 0
    cntfid0 = periph_register_property(0x020)

    def log_state(self) -> None:
        log.info("TSGEN state:")
        log.info(f"  CNTCR: 0x{self.cntcr:09_x}")
        log.info(f"  CNTFID0: 0x{self.cntfid0:09_x}")

    def configure(self, clock_rate: int = TS_CLOCK_RATE) -> None:
        self.unlock()
        self.cntfid0 = clock_rate
        self.cntcr = 1
        self.lock()


# Trace ID used for STM traces
TRACE_ID_STM_GLOBAL = 0x40


class STM(CoresightPeripheral):
    # Hardware Event Enable Register
    stmheer = periph_register_property(0xD00)
    # Hardware Event Bank Select Register
    stmhebsr = periph_register_property(0xD60)
    # Hardware Event Master Control Register
    stmhemcr = periph_register_property(0xD64)
    # Hardware Event Master Number Register
    stmhemastr = periph_register_property(0xDF4)
    # Stimulus Port Enable Register
    stmsper = periph_register_property(0xE00)
    # Trace Control and Status Register
    stmtcsr = periph_register_property(0xE80)
    # Timestamp Frequency Register
    stmtsfreqr = periph_register_property(0xE8C)
    # Synchronization Control Register
    stmsyncr = periph_register_property(0xE90)
    # Auxiliary Control Register
    stmauxcr = periph_register_property(0xE94)

    def log_state(self) -> None:
        log.info("STM state:")
        log.info(f"  STMHEER: 0x{self.stmheer:09_x}")
        log.info(f"  STMHEMCR: 0x{self.stmhemcr:09_x}")
        log.info(f"  STMSPER: 0x{self.stmsper:09_x}")
        log.info(f"  STMTCSR: 0x{self.stmtcsr:09_x}")
        log.info(f"  STMTSFREQR: 0x{self.stmtsfreqr:09_x}")
        log.info(f"  STMSYNCR: 0x{self.stmsyncr:09_x}")
        log.info(f"  STMAUXCR: 0x{self.stmauxcr:09_x}")
        log.info(f"  AUTHSTATUS: 0x{self.authstatus:09_x}")

    def configure(
        self,
        trace_id: int = TRACE_ID_STM_GLOBAL,
        hw_events: int = 0xFFFF_FFFF,
        clock_rate: int = TS_CLOCK_RATE,
        sync_byte_count: int = 128,
    ) -> None:
        self.unlock()
        self.stmauxcr = 1
        self.stmtsfreqr = clock_rate
        self.stmsyncr = sync_byte_count & 0xFFF
        self.stmsper = 0  # 0xFFFF_FFFF
        self.stmhebsr = 0
        self.stmheer = hw_events
        self.stmhemcr = 1
        self.stmtcsr = (trace_id << 16) | (1 << 3) | (1 << 2) | (1 << 1) | (1 << 0)
        # self.stmtcsr = (trace_id << 16) | (1 << 1) | (1 << 0)
        self.lock()

        self.log_state()

    def start(self) -> None:
        self.unlock()
        self.stmtcsr |= 1 << 0
        self.lock()

    def stop(self) -> None:
        self.unlock()
        self.stmtcsr &= ~(1 << 0)
        self.lock()


class ETB(CoresightPeripheral):
    class FFCR(enum.IntFlag):
        # Enable formatting.
        EN_FTC = 1 << 0
        # When EnFTC is 1, this bit controls whether triggers are recorded in the trace stream.
        EN_FCONT = 1 << 1
        # Enables use of the flushin input.
        F_ON_FLIN = 1 << 4
        # Flushes the data in the system when a trigger event occurs.
        F_ON_TRIG = 1 << 5
        # Initiates a manual flush.
        # This bit is set to 0 after the flush has been serviced.
        F_ON_MAN = 1 << 6
        # Indicates a trigger when trigin is asserted.
        TRIG_IN = 1 << 8
        # Indicates a trigger on a trigger event.
        TRIG_EVT = 1 << 9
        # Indicates a Trigger-on-Flush completion.
        TRIG_FL = 1 << 10
        # Stops trace capture after the next flush completes.
        STOP_FL = 1 << 12
        # Stops trace capture after a trigger event is observed.
        STOP_TRIG = 1 << 13

    class STS(enum.IntFlag):
        # The flag indicates whether the RAM is full or not.
        FULL = 1 << 0
        # The Triggered bit is set when the component observes a trigger
        # during programming the FFCR.
        TRIGGERED = 1 << 1
        # The acquisition complete flag indicates that the capture is completed when the formatter
        # stops because of any of the methods defined in the FFCR, or CTL.TraceCaptEn is 0.
        # This sets FFSR.FtStopped to 1.
        ACQ_COMP = 1 << 2
        # Formatter pipeline is empty. All data is stored to RAM.
        FT_EMPTY = 1 << 3

    # RAM Depth Register
    rdp = periph_register_property(0x004)
    # Status Register
    sts = periph_register_property(0x00C)
    # RAM Read Data Register
    rrd = periph_register_property(0x010)
    # RAM Read Pointer Register
    rrp = periph_register_property(0x014)
    # RAM Write Pointer Register
    rwp = periph_register_property(0x018)
    # Trigger Counter Register
    trg = periph_register_property(0x01C)
    # Control Register
    ctl = periph_register_property(0x020)
    # RAM Write Data Register
    rwd = periph_register_property(0x024)
    # Formatter and Flush Status Register
    ffsr = periph_register_property(0x300)
    # Formatter and Flush Control Register
    ffcr = periph_register_property(0x304)

    def log_state(self) -> None:
        self.unlock()
        log.info("ETB state:")
        log.info(f"  RDP: 0x{self.rdp:09_x}")
        log.info(f"  STS: 0x{self.sts:09_x}")
        log.info(f"  RRP: 0x{self.rrp:09_x}")
        log.info(f"  RWP: 0x{self.rwp:09_x}")
        log.info(f"  CTL: 0x{self.ctl:09_x}")
        log.info(f"  FFSR: 0x{self.ffsr:09_x}")
        log.info(f"  FFCR: 0x{self.ffcr:09_x}")
        log.info(f"  LAR: 0x{self.lar:09_x}")
        log.info(f"  LSR: 0x{self.lsr:09_x}")
        log.info(f"  AUTHSTATUS: 0x{self.authstatus:09_x}")
        self.lock()

    def configure(self) -> None:
        self.unlock()
        self.ctl = 0
        # self.ffcr = ETB.FFCR.EN_FTC | ETB.FFCR.EN_FCONT | ETB.FFCR.STOP_FL
        self.ffcr = ETB.FFCR.STOP_FL
        self.rrp = 0
        self.rwp = 0
        self.lock()

    @property
    def full(self) -> bool:
        return bool(self.sts & 1)

    def start(self) -> None:
        self.unlock()
        self.ctl = 1
        self.lock()

    def stop(self) -> None:
        self.unlock()

        log.info("Disabling trace")

        self.ctl = 0

        log.info("Waiting for formatter pipeline to empty")

        t_start = perf_counter()
        while True:
            if self.sts & ETB.STS.FT_EMPTY:
                log.info("Formatter pipeline is empty")
                break
            if perf_counter() - t_start > 0.050:
                log.error("Timeout waiting for formatter pipeline to empty out")
                break
        self.lock()

    def readall(self) -> bytes:
        self.unlock()
        if self.ctl & 1 != 0:
            raise RuntimeError("ETB must be stopped before reading")

        write_pointer = self.rwp
        data = bytearray()

        # Start reading at start
        if self.full:
            self.rrp = write_pointer + 1 % self.rdp

        log.info("Reading data")
        while True:
            read_pointer = self.rrp
            if read_pointer == write_pointer:
                log.info(f"RRP 0x{read_pointer:09_x} == RWP 0x{write_pointer:09_x}")
                break
            value = self.rrd
            data.extend(value.to_bytes(4, "little"))

        # Reset
        self.rrp = 0
        self.rwp = 0

        self.lock()

        return bytes(data)


def reg_bank_get(address: int) -> int:
    return (address & 0xF0) >> 4


def reg_index_get(address: int) -> int:
    return (address & 0x0F) // 4


def ap_register_property(address: int) -> property:
    def get_register(self) -> int:
        self._jlink.coresight_write(
            reg=reg_index_get(DP_REG_SELECT),
            data=int.from_bytes(
                SelectRegisterBits(APSEL=self._ap_id, APBANKSEL=reg_bank_get(address)), "little"
            ),
            ap=False,
        )
        return self._jlink.coresight_read(reg=reg_index_get(address), ap=True)

    def set_register(self, val: int) -> None:
        self._jlink.coresight_write(
            reg=reg_index_get(DP_REG_SELECT),
            data=int.from_bytes(
                SelectRegisterBits(APSEL=self._ap_id, APBANKSEL=reg_bank_get(address)), "little"
            ),
            ap=False,
        )
        self._jlink.coresight_write(reg=reg_index_get(address), data=val, ap=True)

    return property(get_register, set_register)


class MemAp:
    def __init__(self, jlink: pylink.JLink, ap_id: int) -> None:
        self._jlink = jlink
        self._ap_id = ap_id

    csw = ap_register_property(0x00)
    tar = ap_register_property(0x04)
    drw = ap_register_property(0x0C)
    bd0 = ap_register_property(0x10)
    bd1 = ap_register_property(0x14)
    bd2 = ap_register_property(0x18)
    bd3 = ap_register_property(0x1C)
    mbt = ap_register_property(0x20)
    t0tr = ap_register_property(0x30)
    cfg1 = ap_register_property(0xE0)
    base = ap_register_property(0xF0)


def tdd_configure(conn: IronSideCall, config: TddConfig) -> TddConfigureResult:
    """Configure TDD via IronSide call."""
    rsp_args = conn.do_transaction(CALL_ID_TDD, [config.value])
    retcode = reinterpret_signed(rsp_args[0]).value
    result = TddConfigureResult(retcode)
    match (config, result):
        case (TddConfig.OFF, TddConfigureResult.SUCCESS):
            log.info("TDD disabled")
        case (TddConfig.OFF, other):
            RuntimeError(f"Failed to disable TDD - {other.name}")
        case (TddConfig.ON_DEFAULT, TddConfigureResult.SUCCESS):
            log.info("TDD enabled")
        case (TddConfig.ON_DEFAULT, other):
            RuntimeError(f"Failed to enable TDD - {other.name}")
    return result


def reinterpret_signed(val: c.c_uint32) -> c.c_int32:
    return c.cast(c.pointer(val), c.POINTER(c.c_int32)).contents


class BellboardAddress(int):
    @property
    def tx_task_addrs(self) -> Sequence[int]:
        return range(self, self + 32 * 0x4, 0x4)

    @property
    def rx_event_addrs(self) -> Sequence[int]:
        return range(self + 0x100, self + 0x100 + 32 * 0x4, 0x4)

    @property
    def rx_inten_addrs(self) -> Sequence[int]:
        return range(self + 0x300, self + 0x300 + 4 * 0x10, 0x10)


class DCacheAddress(int):
    @property
    def flush_line_addr(self) -> int:
        return self + 0x01C

    @property
    def invalidate_line_addr(self) -> int:
        return self + 0x014

    @property
    def lineaddr_addr(self) -> int:
        return self + 0x410

    @property
    def status_addr(self) -> int:
        return self + 0x400

    @property
    def enable_addr(self) -> int:
        return self + 0x404


CALL_ID_TDD = 4


class TddConfig(Enum):
    OFF = 1
    ON_DEFAULT = 2


class TddConfigureResult(Enum):
    SUCCESS = 0
    ERROR_INVALID_CONFIG = 1


class IronSideCallStatus(Enum):
    IDLE = 0
    SUCCESS = 1
    RSP_ERR_UNKNOWN_STATUS = 2
    RSP_ERR_EXPIRED_STATUS = 3
    RSP_ERR_UNKNOWN_ID = 4
    RSP_ERR_EXPIRED_ID = 5
    REQ = 6

    def __int__(self) -> int:
        return self.value


CallBufferArgs = c.c_uint32 * 7


class CallBuffer(c.LittleEndianStructure):
    _pack_ = 1
    _fields_ = [("status", c.c_uint16), ("id", c.c_uint16), ("args", CallBufferArgs)]

    @property
    def status_enum(self) -> IronSideCallStatus:
        return IronSideCallStatus(self.status)

    @status_enum.setter
    def status_enum(self, value: IronSideCallStatus) -> None:
        self.status = int(value)


class IronSideCallResponseError(RuntimeError):
    def __init__(self, rsp_err: IronSideCallStatus) -> None:
        self._rsp_err = rsp_err
        super().__init__(
            f"server responded with error: {self._rsp_err.name} ({self._rsp_err.value})"
        )

    @property
    def rsp_err(self) -> IronSideCallStatus:
        return self._rsp_err


class IronSideCallTimeoutError(TimeoutError): ...


class IronSideCallBadStatusError(RuntimeError):
    def __init__(self, status: int) -> None:
        self._status = status
        super().__init__(f"failed to parse status read from IPC buffer: {self._status}")


# Address of the IPC buffer used to communicate with IronSide SE
APP_IPC_BUFFER_ADDR = 0x2F88_FB80
# Address of the Bellboard peripheral used to signal TX to IronSide SE
IRONSIDE_BELLBOARD_ADDR = BellboardAddress(0x5F09_9000)
# Bellboard TASKS_TRIGGER number used to signal TX to IronSide SE
IRONSIDE_BELLBOARD_TASK_NUM = 12
# Bellboard used to receive RX signal from IronSide SE
APP_BELLBOARD_ADDR = BellboardAddress(0x5F09_A000)
# Bellboard EVENTS_TRIGGERED number used to receive RX signal from IronSide SE
APP_BELLBOARD_RX_EVENT_NUM = 0
# Address of the DCACHE peripheral
APP_DCACHE_ADDR = DCacheAddress(0xE008_3000)


class IronSideCall:
    def __init__(
        self,
        jlink: pylink.JLink,
        *,
        tx_bellboard: BellboardAddress = IRONSIDE_BELLBOARD_ADDR,
        tx_task_num: int = IRONSIDE_BELLBOARD_TASK_NUM,
        rx_bellboard: BellboardAddress = APP_BELLBOARD_ADDR,
        rx_event_num: int = APP_BELLBOARD_RX_EVENT_NUM,
        buffer_addr: int = APP_IPC_BUFFER_ADDR,
        dcache: DCacheAddress = APP_DCACHE_ADDR,
    ) -> None:
        self._jlink = jlink
        self._tx_bellboard = tx_bellboard
        self._tx_task_num = tx_task_num
        self._rx_bellboard = rx_bellboard
        self._rx_event_num = rx_event_num
        self._buffer_addr = buffer_addr
        self._dcache = dcache

    @property
    def _tx_task_addr(self) -> int:
        return self._tx_bellboard.tx_task_addrs[self._tx_task_num]

    @property
    def _rx_event_addr(self) -> int:
        return self._rx_bellboard.rx_event_addrs[self._rx_event_num]

    @contextmanager
    def block_firmware_ipc(self):
        prev_halted = self._jlink.halted
        self._jlink.halt()

        inten_to_restore = []
        for inten_addr in self._rx_bellboard.rx_inten_addrs:
            prev_inten = self._jlink.memory_read32(inten_addr, 1)[0]
            masked_inten = prev_inten & ~(1 << self._rx_event_num)
            if masked_inten != prev_inten:
                self._jlink.memory_write32(inten_addr, [masked_inten])
                inten_to_restore.append(prev_inten)
            else:
                inten_to_restore.append(None)
        try:
            yield self
        finally:
            for inten_addr, prev_inten in zip(
                self._rx_bellboard.rx_inten_addrs,
                inten_to_restore,
                strict=True,
            ):
                if prev_inten is not None:
                    self._jlink.memory_write32(inten_addr, [prev_inten])

            if not prev_halted:
                self._jlink.restart()

    def _dcache_is_enabled(self) -> bool:
        enable = self._jlink.memory_read32(self._dcache.enable_addr, 1)[0]
        return enable != 0

    def _dcache_wait_for_ready(self) -> None:
        sleep(0.010)
        status = self._jlink.memory_read32(self._dcache.status_addr, 1)[0]
        if status == 1:
            raise TimeoutError("Cache operation took too long, cache still busy")

    def _dcache_flush_line(self, addr: int) -> None:
        self._dcache_wait_for_ready()
        self._jlink.memory_write32(self._dcache.lineaddr_addr, [addr | (1 << 28)])
        self._jlink.memory_write32(self._dcache.flush_line_addr, [0x1])
        self._dcache_wait_for_ready()

    def _dcache_invalidate_line(self, addr: int) -> None:
        self._dcache_wait_for_ready()
        self._jlink.memory_write32(self._dcache.lineaddr_addr, [addr | (1 << 28)])
        self._jlink.memory_write32(self._dcache.invalidate_line_addr, [0x1])
        self._dcache_wait_for_ready()

    def do_transaction(
        self,
        call_id: int | c.c_uint32,
        args: list[int | c.c_uint32],
    ) -> list[c.c_uint32]:
        self.write_request(call_id, args)
        return self.read_response()

    def write_request(
        self,
        call_id: int | c.c_uint32,
        args: list[int | c.c_uint32],
    ) -> None:
        call_buffer = CallBuffer(
            status=int(IronSideCallStatus.REQ),
            id=call_id,
            args=CallBufferArgs(*args),
        )
        call_buffer_data = list(bytes(call_buffer))
        self._jlink.memory_write8(self._buffer_addr, call_buffer_data)
        if self._dcache_is_enabled():
            self._dcache_flush_line(self._buffer_addr)
        self._jlink.memory_write32(self._tx_task_addr, [0x1])

    def read_response(
        self,
        timeout: int | float | None = 1.0,
    ) -> list[c.c_uint32]:
        timeout_s = timeout if timeout is not None else float("inf")
        has_event = False
        has_data = False
        call_buffer = None

        start = perf_counter()

        while not has_data:
            has_event = False
            while not has_event:
                has_event = bool(self._jlink.memory_read32(self._rx_event_addr, 1)[0])

                if has_event:
                    self._jlink.memory_write32(self._rx_event_addr, [0])
                if (perf_counter() - start) > timeout_s:
                    break

            if self._dcache_is_enabled():
                self._dcache_invalidate_line(self._buffer_addr)

            call_buffer_data = bytes(
                self._jlink.memory_read8(self._buffer_addr, c.sizeof(CallBuffer))
            )
            call_buffer = CallBuffer.from_buffer_copy(call_buffer_data)
            has_data = call_buffer.status not in (
                IronSideCallStatus.IDLE.value,
                IronSideCallStatus.REQ.value,
            )

            # Set the call buffer to IDLE
            call_buffer_empty = CallBuffer(
                status=int(IronSideCallStatus.IDLE),
                id=0,
            )
            call_buffer_data = bytes(call_buffer_empty)
            self._jlink.memory_write8(self._buffer_addr, list(call_buffer_data))
            if self._dcache_is_enabled():
                self._dcache_flush_line(self._buffer_addr)

            if (perf_counter() - start) > timeout_s:
                break

        if not has_event:
            raise IronSideCallTimeoutError(
                f"timed out waiting for RX event at 0x{self._rx_event_addr:09_x}"
            )
        if not has_data:
            raise IronSideCallTimeoutError("timed out waiting for response status")

        assert call_buffer is not None

        try:
            rsp_status = call_buffer.status_enum
        except ValueError as e:
            raise IronSideCallBadStatusError(call_buffer.status) from e

        if rsp_status != IronSideCallStatus.SUCCESS:
            raise IronSideCallResponseError(rsp_status)

        return [c.c_uint32(a) for a in call_buffer.args]


if __name__ == "__main__":
    main()
