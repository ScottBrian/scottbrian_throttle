"""Module _conftest.

Copyright (C) 2026 Scott Tuttle
All rights reserved
Licensed under the MIT License. See LICENSE file in the project root for
details
"""

########################################################################
# Standard Library
########################################################################
import logging
from collections import defaultdict
from dataclasses import dataclass
from email.policy import default
from enum import Enum, auto
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator


########################################################################
# Third Party
########################################################################
import numpy as np
import pandas as pd
import pytest

########################################################################
# Local
########################################################################
from scottbrian_utils.exc_hook import ExcHook


########################################################################
# logging
########################################################################
logging.basicConfig(
    filename="MyLogFile.log",
    filemode="w",
    level=logging.DEBUG,
    format=(
        "%(asctime)s "
        "[%(levelname)8s] "
        "(Thread ID: %(thread)d) "
        "(Name: %(threadName)s) "
        "%(name)s "
        "%(filename)s:"
        "%(funcName)s:"
        "%(lineno)d -> "
        "%(message)s"
    ),
    datefmt="%H:%M:%S",
)

logger = logging.getLogger(__name__)


########################################################################
# thread_exc
#
# Usage:
# The thread_exc is an autouse fixture which means it does not need to
# be specified as an argument in the test case methods. If a thread
# fails, such as an assertion error, then thread_exc will capture the
# error and raise it for the thread, and will also raise it during
# cleanup processing for the mainline to ensure the test case fails.
# Without thread_exc, any uncaptured thread failure will appear in the
# output, but the test case itself will not fail.
#
########################################################################
@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse]
def thread_exc(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Generator[ExcHook]:
    """Instantiate and return a ThreadExc for testing.

    Args:
        monkeypatch: pytest fixture used to modify code for testing
        request: for pytest

    Yields:
        a thread exception handler

    """
    logger.debug(f"thread_exc established for {request.node=}")
    with ExcHook(monkeypatch) as exc_hook:
        yield exc_hook


########################################################################
# test_state fixture
########################################################################
class StateCat(Enum):
    """Choose the test mode for sync or async."""

    TEST_NUM = auto()
    ZERO_PATH = auto()
    RESULTS = auto()


########################################################################
# ENUM for thread args
########################################################################
class ThreadCount(Enum):
    """Choose the test mode for sync or async."""

    ZERO = 0
    ONE = 1
    TWO = 2
    EIGHT = 8


########################################################################
# test_state fixture
########################################################################
class RunMode(Enum):
    """Choose the test mode for sync or async."""

    SYNC = auto()
    SYNC_CONVERT = auto()
    ASYNC = auto()


class IntervalPath(Enum):
    """Choose the zero intervals for the path stage."""

    CREATE = auto()
    START = auto()
    THROTTLE_ARRIVAL = auto()
    THROTTLE_SEND = auto()
    TARGET_ARRIVAL = auto()
    TARGET_RETURN = auto()


class IntervalCat(Enum):
    """Choose the zero intervals for the path stage."""

    EXPECTED = auto()
    ACTUAL = auto()
    DIFF = auto()
    RATIO = auto()


def nested_dict() -> defaultdict:
    """Return a defaultdict."""
    return defaultdict(nested_dict)


class ZeroDelayIntervals:
    """Baseline intervals to use for zero delay path values."""

    def __init__(self) -> None:
        """Initialize the BaseLineIntervals."""

        # two_level_index = [
        #     ["zero_thread", "one_thread", "multi_thread"],
        #     ["sync", "sync_convert", "async"],
        # ]
        two_level_index = [
            list(ThreadCount),
            list(RunMode),
        ]
        index_len = len(two_level_index[0]) * len(two_level_index[1])
        # col_names = [
        #     "create",
        #     "start",
        #     "throttle_arrival",
        #     "throttle_send",
        #     "target_arrival",
        #     "target_return",
        # ]
        col_names = list(IntervalPath)

        self.expected_path_overhead = pd.DataFrame(
            data=np.zeros(shape=(index_len, len(col_names))),
            index=pd.MultiIndex.from_product(
                iterables=two_level_index, names=["thread_count", "run_mode"]
            ),
            columns=col_names,
        )
        print("\nexpected_path_overhead dataframe:\n", self.expected_path_overhead)
        self.zero_path_intervals = nested_dict()
        self.zero_path_intervals[StateCat.TEST_NUM] = 0

        # SYNC
        self.zero_path_intervals[StateCat.ZERO_PATH][RunMode.SYNC][
            IntervalPath.CREATE
        ] = 0.0
        self.zero_path_intervals[StateCat.ZERO_PATH][RunMode.SYNC][
            IntervalPath.START
        ] = 0.0
        self.zero_path_intervals[StateCat.ZERO_PATH][RunMode.SYNC][
            IntervalPath.THROTTLE_ARRIVAL
        ] = 0.0
        self.zero_path_intervals[StateCat.ZERO_PATH][RunMode.SYNC][
            IntervalPath.THROTTLE_SEND
        ] = 0.0
        self.zero_path_intervals[StateCat.ZERO_PATH][RunMode.SYNC][
            IntervalPath.TARGET_ARRIVAL
        ] = 0.0
        self.zero_path_intervals[StateCat.ZERO_PATH][RunMode.SYNC][
            IntervalPath.TARGET_RETURN
        ] = 0.0

        # SYNC_CONVERT
        self.zero_path_intervals[StateCat.ZERO_PATH][RunMode.SYNC_CONVERT][
            IntervalPath.CREATE
        ] = 0.0
        self.zero_path_intervals[StateCat.ZERO_PATH][RunMode.SYNC_CONVERT][
            IntervalPath.START
        ] = 0.0
        self.zero_path_intervals[StateCat.ZERO_PATH][RunMode.SYNC_CONVERT][
            IntervalPath.THROTTLE_ARRIVAL
        ] = 0.0
        self.zero_path_intervals[StateCat.ZERO_PATH][RunMode.SYNC_CONVERT][
            IntervalPath.THROTTLE_SEND
        ] = 0.0
        self.zero_path_intervals[StateCat.ZERO_PATH][RunMode.SYNC_CONVERT][
            IntervalPath.TARGET_ARRIVAL
        ] = 0.0
        self.zero_path_intervals[StateCat.ZERO_PATH][RunMode.SYNC_CONVERT][
            IntervalPath.TARGET_RETURN
        ] = 0.0

        # ASYNC
        self.zero_path_intervals[StateCat.ZERO_PATH][RunMode.ASYNC][
            IntervalPath.CREATE
        ] = 0.0
        self.zero_path_intervals[StateCat.ZERO_PATH][RunMode.ASYNC][
            IntervalPath.START
        ] = 0.0
        self.zero_path_intervals[StateCat.ZERO_PATH][RunMode.ASYNC][
            IntervalPath.THROTTLE_ARRIVAL
        ] = 0.0
        self.zero_path_intervals[StateCat.ZERO_PATH][RunMode.ASYNC][
            IntervalPath.THROTTLE_SEND
        ] = 0.0
        self.zero_path_intervals[StateCat.ZERO_PATH][RunMode.ASYNC][
            IntervalPath.TARGET_ARRIVAL
        ] = 0.0
        self.zero_path_intervals[StateCat.ZERO_PATH][RunMode.ASYNC][
            IntervalPath.TARGET_RETURN
        ] = 0.0

        # RESULTS
        #     {
        #         StateCat.TEST_NUM: 0,
        #         StateCat.ZERO_PATH: {
        #             RunMode.SYNC: {
        #                 IntervalPath.CREATE: 0.0,
        #                 IntervalPath.START: 0.0,
        #                 IntervalPath.THROTTLE_ARRIVAL: 0.0,
        #                 IntervalPath.THROTTLE_SEND: 0.0,
        #                 IntervalPath.TARGET_ARRIVAL: 0.0,
        #                 IntervalPath.TARGET_RETURN: 0.0,
        #             },
        #             RunMode.SYNC_CONVERT: {
        #                 IntervalPath.CREATE: 0.0,
        #                 IntervalPath.START: 0.0,
        #                 IntervalPath.THROTTLE_ARRIVAL: 0.0,
        #                 IntervalPath.THROTTLE_SEND: 0.0,
        #                 IntervalPath.TARGET_ARRIVAL: 0.0,
        #                 IntervalPath.TARGET_RETURN: 0.0,
        #             },
        #             RunMode.ASYNC: {
        #                 IntervalPath.CREATE: 0.0,
        #                 IntervalPath.START: 0.0,
        #                 IntervalPath.THROTTLE_ARRIVAL: 0.0,
        #                 IntervalPath.THROTTLE_SEND: 0.0,
        #                 IntervalPath.TARGET_ARRIVAL: 0.0,
        #                 IntervalPath.TARGET_RETURN: 0.0,
        #             },
        #         },
        #         StateCat.RESULTS: {
        #             0: {
        #                 IntervalPath.CREATE: {
        #                     IntervalCat.EXPECTED: 0.0,
        #                     IntervalCat.ACTUAL: 0.0,
        #                     IntervalCat.DIFF: 0.0,
        #                     IntervalCat.RATIO: 0.0,
        #                 },
        #                 IntervalPath.START: {
        #                     IntervalCat.EXPECTED: 0.0,
        #                     IntervalCat.ACTUAL: 0.0,
        #                     IntervalCat.DIFF: 0.0,
        #                     IntervalCat.RATIO: 0.0,
        #                 },
        #                 IntervalPath.THROTTLE_ARRIVAL: {
        #                     IntervalCat.EXPECTED: 0.0,
        #                     IntervalCat.ACTUAL: 0.0,
        #                     IntervalCat.DIFF: 0.0,
        #                     IntervalCat.RATIO: 0.0,
        #                 },
        #                 IntervalPath.THROTTLE_SEND: {
        #                     IntervalCat.EXPECTED: 0.0,
        #                     IntervalCat.ACTUAL: 0.0,
        #                     IntervalCat.DIFF: 0.0,
        #                     IntervalCat.RATIO: 0.0,
        #                 },
        #                 IntervalPath.TARGET_ARRIVAL: {
        #                     IntervalCat.EXPECTED: 0.0,
        #                     IntervalCat.ACTUAL: 0.0,
        #                     IntervalCat.DIFF: 0.0,
        #                     IntervalCat.RATIO: 0.0,
        #                 },
        #                 IntervalPath.TARGET_RETURN: {
        #                     IntervalCat.EXPECTED: 0.0,
        #                     IntervalCat.ACTUAL: 0.0,
        #                     IntervalCat.DIFF: 0.0,
        #                     IntervalCat.RATIO: 0.0,
        #                 },
        #             }
        #         },
        #     },
        # )


@pytest.fixture(scope="session")
def test_intervals_state() -> ZeroDelayIntervals:
    """Used to pass the global SharedState to test cases.

    Returns:
        The set of intervals to use for zero delay path values.

    """
    return ZeroDelayIntervals()


########################################################################
# parameter sets
########################################################################
def pytest_addoption(parser: pytest.Parser) -> None:
    """Used to determine which set of tests is being run."""
    parser.addoption("--all", action="store_true", help="run all combinations")


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:  # ruff: ignore[complex-structure, too-many-branches]
    """Used to determine which set of args to use."""
    running_all_tests_values: tuple[str, ...]
    if "running_all_tests_arg" in metafunc.fixturenames:
        if metafunc.config.getoption("all"):
            running_all_tests_values = ("all",)
        else:
            running_all_tests_values = ("not_all",)
        metafunc.parametrize("running_all_tests_arg", running_all_tests_values)

    reqs_per_sec_values: tuple[float | int, ...]
    if "reqs_per_sec_arg" in metafunc.fixturenames:
        if metafunc.config.getoption("all"):
            reqs_per_sec_values = (0.5, 1, 2, 3)
        else:
            reqs_per_sec_values = (3,)
        metafunc.parametrize("reqs_per_sec_arg", reqs_per_sec_values)

    if "reqs_per_sec_2_arg" in metafunc.fixturenames:
        if metafunc.config.getoption("all"):
            reqs_per_sec_2_values = (
                1,
                2,
            )
        else:
            reqs_per_sec_2_values = (3,)
        metafunc.parametrize("reqs_per_sec_2_arg", reqs_per_sec_2_values)

    if "bucket_size_arg" in metafunc.fixturenames:
        bucket_size_values: tuple[float | int, ...]
        if metafunc.config.getoption("all"):
            bucket_size_values = (1, 1.4, 2, 3)
        else:
            bucket_size_values = (1, 3)
        metafunc.parametrize("bucket_size_arg", bucket_size_values)

    if "send_interval_mult_arg" in metafunc.fixturenames:
        send_interval_mult_values: tuple[float | int, ...]
        if metafunc.config.getoption("all"):
            send_interval_mult_values = (0.0, 0.9, 1.0, 1.1)
        else:
            send_interval_mult_values = (0.0, 1.1)
        metafunc.parametrize("send_interval_mult_arg", send_interval_mult_values)

    # Note: number of threads cannot exceed 8
    if "thread_count_1_arg" in metafunc.fixturenames:
        thread_count_1_values: tuple[ThreadCount, ...]
        if metafunc.config.getoption("all"):
            thread_count_1_values = (ThreadCount.ZERO, ThreadCount.ONE, ThreadCount.TWO)
        else:
            thread_count_1_values = (ThreadCount.ZERO, ThreadCount.ONE)
        metafunc.parametrize("thread_count_1_arg", thread_count_1_values)

    if "thread_count_2_arg" in metafunc.fixturenames:
        thread_count_2_values: tuple[ThreadCount, ...]
        if metafunc.config.getoption("all"):
            thread_count_2_values = (
                ThreadCount.ZERO,
                ThreadCount.TWO,
                ThreadCount.EIGHT,
            )
        else:
            thread_count_2_values = (ThreadCount.ZERO, ThreadCount.ONE)
        metafunc.parametrize("thread_count_2_arg", thread_count_2_values)

    if "thread_count_3_arg" in metafunc.fixturenames:
        thread_count_3_values: tuple[ThreadCount, ...]
        if metafunc.config.getoption("all"):
            thread_count_3_values = (
                ThreadCount.ONE,
                ThreadCount.TWO,
                ThreadCount.EIGHT,
            )
        else:
            thread_count_3_values = (ThreadCount.ONE,)
        metafunc.parametrize("thread_count_3_arg", thread_count_3_values)
