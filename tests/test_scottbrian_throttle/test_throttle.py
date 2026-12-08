"""Module test_throttle.

Copyright (C) 2026 Scott Tuttle
All rights reserved
Licensed under the MIT License. See LICENSE file in the project root for
details
"""

########################################################################
# Standard Library
########################################################################
import asyncio
import concurrent.futures
import gc
import inspect
import logging
import math
import random
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from enum import Enum, auto
from time import perf_counter_ns
from typing import Any, Final, ParamSpec, TypeVar, cast
from unittest.mock import patch

########################################################################
# Third Party
########################################################################
import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError
from scottbrian_utils.diag_msg import get_caller_info
from scottbrian_utils.entry_trace import etrace
from scottbrian_utils.flower_box import print_flower_box_msg as flowers
from scottbrian_utils.log_verifier import LogVer
from scottbrian_utils.pauser import Pauser
from scottbrian_utils.testlib_verifier import verify_lib

########################################################################
# Local
########################################################################
import scottbrian_throttle
from scottbrian_throttle.throttle import FuncWithThrottleAttr, throttle
from scottbrian_throttle.throttle_blocks import Throttle

from .conftest import (
    IntervalCat,
    IntervalPath,
    PathIntervalMetrics,
    RunMode,
    StateCat,
    ThreadCount,
)

########################################################################


logger = logging.getLogger(__name__)


P = ParamSpec("P")
R = TypeVar("R")
F = TypeVar("F", bound=Callable[..., Any])

########################################################################
# Constants
########################################################################
MAX_RATIO_EXP_VS_ACT_DELAY = 1.10
Max_Diff_Threshold_SECS = 0.5


########################################################################
# Throttle test exceptions
########################################################################
class TestThrottleError(Exception):
    """Base class for exception in this module."""


class MethodType(Enum):
    """Choose the method type used for test."""

    INSTANCE = auto()
    STATIC = auto()
    CLASS = auto()


class RequestStyle(Enum):
    """Choose the method type used for test."""

    NO_ARGS = 0
    POS_1 = auto()
    POS_2 = auto()
    KW_1 = auto()
    KW_2 = auto()
    POS_1_KW_1 = auto()
    POS_2_KW_2 = auto()


########################################################################
# ReqTime data class used for shutdown testing
########################################################################
@dataclass
class ReqTime:
    """ReqTime class for number of completed requests and last time."""

    num_reqs: int = 0
    f_time: float = 0.0
    start_time: float = 0.0
    interval: float = 0.0
    arrival_time: float = 0.0


@dataclass
class MeanIntervals:
    """Contains mean intervals."""

    sum_expected_interval_ns: float = 0.0
    sum_actual_interval_ns: float = 0.0
    mean_expected_interval_ns: float = 0.0
    mean_expected_interval_sec: float = 0.0
    mean_actual_interval_ns: float = 0.0
    mean_actual_interval_sec: float = 0.0
    interval_diff_ns: float = 0.0
    interval_diff_sec: float = 0.0
    interval_diff_ratio: float = 0.0

    def set_values(self, num_values: int) -> None:
        self.mean_expected_interval_ns = self.sum_expected_interval_ns / num_values
        self.mean_expected_interval_sec = self.mean_expected_interval_ns * NS_2_SECS

        self.mean_actual_interval_ns = self.sum_actual_interval_ns / num_values
        self.mean_actual_interval_sec = self.mean_actual_interval_ns * NS_2_SECS

        self.interval_diff_ns = (
            self.mean_actual_interval_ns - self.mean_expected_interval_ns
        )
        self.interval_diff_sec = self.interval_diff_ns * NS_2_SECS

        self.interval_diff_ratio = -0.99
        if self.mean_expected_interval_ns != 0:
            self.interval_diff_ratio = (
                self.mean_actual_interval_ns / self.mean_expected_interval_ns
            )


@dataclass
class ExpectedAndActualTimes:
    """ExpectedAndActualTimes used to track times and intervals."""

    expected_time_ns: float = 0.0
    actual_time_ns: float = 0.0
    expected_interval_ns: float = 0.0
    expected_interval_sec: float = 0.0
    actual_interval_ns: float = 0.0
    actual_interval_sec: float = 0.0
    interval_diff_ns: float = 0.0
    interval_diff_sec: float = 0.0
    interval_diff_ratio: float = 0.0

    def set_values(
        self, expected_interval_ns: float, other_item: ExpectedAndActualTimes
    ) -> None:
        self.expected_interval_ns = expected_interval_ns
        self.expected_interval_sec = self.expected_interval_ns * NS_2_SECS

        self.expected_time_ns = other_item.actual_time_ns + expected_interval_ns

        self.actual_interval_ns = self.actual_time_ns - other_item.actual_time_ns
        self.actual_interval_sec = self.actual_interval_ns * NS_2_SECS

        self.interval_diff_ns = self.actual_interval_ns - self.expected_interval_ns
        self.interval_diff_sec = self.interval_diff_ns * NS_2_SECS

        if self.expected_interval_ns > 0:
            self.interval_diff_ratio = (
                self.actual_interval_ns / self.expected_interval_ns
            )


########################################################################
# RequestItem data class used to track requests
########################################################################
@dataclass
class RequestItem:
    """RequestItem class used to gather times for a request."""

    # the req_id is assigned when the request item is created
    req_id: int = 0

    # arrival_idx is assigned by the req target code when entered
    arrival_idx: int = 0

    # thread_idx identifies the thread where the request is run
    thread_idx: int = 0

    # delays
    pause_delay_ns: float = 0.0

    lock_delay_ns: float = 0.0

    expected_throttle_delay_ns: float = 0.0
    actual_throttle_delay_ns: float = 0.0

    # delay time that target function will simulate
    target_delay_time_ns: float = 0.0

    # create time is the start of a request before any pause. The
    # create interval is the time from the previous request return time
    # to this request create time
    create_times: ExpectedAndActualTimes = field(default_factory=ExpectedAndActualTimes)

    # start time is when the request is invoked which then calls the
    # throttle. The start interval is the interval from create to start
    # which includes the pause delay for a pause greater than zero
    start_times: ExpectedAndActualTimes = field(default_factory=ExpectedAndActualTimes)

    # throttle_arrival time is when the lock has been obtained
    throttle_arrival_times: ExpectedAndActualTimes = field(
        default_factory=ExpectedAndActualTimes
    )

    # throttle send time is when the throttle calls the target
    throttle_send_times: ExpectedAndActualTimes = field(
        default_factory=ExpectedAndActualTimes
    )

    # target arrival time is when target is entered from the throttle
    target_arrival_times: ExpectedAndActualTimes = field(
        default_factory=ExpectedAndActualTimes
    )

    # request return time is when the target has finished and returns to
    # the caller. The time includes a target delay, if one.
    target_return_times: ExpectedAndActualTimes = field(
        default_factory=ExpectedAndActualTimes
    )

    expected_request_interval_ns: float = 0.0

    throttle_mode: RunMode = RunMode.SYNC

    throttle_next_target_time_ns: float = 0.0

    # return_time_ns set by sender when req returns
    return_time_ns: float = 0.0


req_style_map: dict[RequestStyle, tuple[str, str, str]] = {
    RequestStyle.NO_ARGS: ("f0", "()", "request_id + 42 + 0"),
    RequestStyle.POS_1: ("f1", "(request_id)", "request_id + 42 + 1"),
    RequestStyle.POS_2: (
        "f2",
        "(request_id, reqs_per_sec_arg)",
        "request_id + 42 + 2",
    ),
    RequestStyle.KW_1: ("f3", "(req_id=request_id)", "request_id + 42 + 3"),
    RequestStyle.KW_2: (
        "f4",
        "(req_id=request_id, interval=s_interval)",
        "request_id + 42 + 4",
    ),
    RequestStyle.POS_1_KW_1: (
        "f5",
        "(req_id=request_id, interval=s_interval)",
        "request_id + 42 + 5",
    ),
    RequestStyle.POS_2_KW_2: (
        "f6",
        "(request_id, reqs_per_sec_arg, bucket_size=1, interval=s_interval)",
        "request_id + 42 + 6",
    ),
}


@dataclass
class MaxDiffs:
    """Contains max differences."""

    max_create_diff: float = 0.0
    max_start_diff: float = 0.0
    max_throttle_arrival_diff: float = 0.0
    max_throttle_send_diff: float = 0.0
    max_target_arrival_diff: float = 0.0
    max_target_return_diff: float = 0.0


random.seed(42)


########################################################################
# TestThrottleCorrectSource
########################################################################
class TestThrottleCorrectSource:
    """Verify that we are testing with correctly built code."""

    ####################################################################
    # test_unique_ts_correct_source
    ####################################################################
    @staticmethod
    def test_throttle_correct_source(running_all_tests_arg: str) -> None:
        """Test unique_ts correct source."""
        print("TESTING FROM PATH:", scottbrian_throttle.__file__)

        exp_path = (
            "PycharmProjects\\scottbrian_throttle\\dist\\unpacked\\scottbrian_throttle"
        )
        if running_all_tests_arg == "all":
            if scottbrian_throttle.__file__ is not None:
                assert exp_path in scottbrian_throttle.__file__

            testlib_path = verify_lib(
                obj_to_check=Throttle,
                str_to_check="PycharmProjects/scottbrian_throttle/dist"
                "/unpacked/scottbrian_throttle",
            )
            logger.debug(f"{testlib_path=}")
            assert testlib_path.endswith("throttle_blocks.py")

        if running_all_tests_arg == "not_all":
            logger.debug(f"not all tests: {scottbrian_throttle.__file__=}")


########################################################################
# TestThrottleBasic class to test Throttle methods
########################################################################
class TestThrottleBasic:
    """Test basic functions of Throttle."""

    ####################################################################
    # repr
    ####################################################################
    @pytest.mark.parametrize("convert_to_async_arg", (True, False))
    @pytest.mark.parametrize("name_arg", ("t1", "t2"))
    # See conftest for additional parametrized args
    @etrace(omit_caller=True)
    @staticmethod
    def test_throttle_repr(
        *,
        reqs_per_sec_arg: float,
        bucket_size_arg: float,
        convert_to_async_arg: bool,
        name_arg: str,
    ) -> None:
        """test_throttle repr with various reqs_per_sec.

        Args:
            reqs_per_sec_arg: request per second
            bucket_size_arg: leaky bucket size
            convert_to_async_arg: choose whether to convert
            name_arg: throttle name


        """
        ################################################################
        # throttle
        ################################################################
        a_throttle = Throttle(
            reqs_per_sec=reqs_per_sec_arg,
            bucket_size=bucket_size_arg,
            convert_to_async=convert_to_async_arg,
            name=name_arg,
        )

        expected_repr_str = (
            f"Throttle("
            f"reqs_per_sec={reqs_per_sec_arg}, "
            f"bucket_size={bucket_size_arg}, "
            f"convert_to_async={convert_to_async_arg}, "
            f"name={name_arg})"
        )

        assert repr(a_throttle) == expected_repr_str


########################################################################
# TestThrottleDecoratorErrors class
########################################################################
class TestThrottleDecoratorErrors:
    """TestThrottleDecoratorErrors class."""

    @staticmethod
    def test_pie_reqs_to_sec_args() -> None:
        """test_throttle using reqs_to_sec arguments."""
        ################################################################
        # bad reqs_per_sec
        ################################################################
        ml_error_msg = re.escape(
            "1 validation error for throttle\nreqs_per_sec\n  "
            "Input should be greater than 0 "
            "[type=greater_than, input_value=-1, input_type=int]",
        )

        with pytest.raises(ValidationError, match=ml_error_msg):

            @throttle(reqs_per_sec=-1)
            def f1() -> None:
                pass

        ml_error_msg = re.escape(
            "1 validation error for throttle\nreqs_per_sec\n  "
            "Input should be greater than 0 "
            "[type=greater_than, input_value=0, input_type=int]",
        )
        with pytest.raises(ValidationError, match=ml_error_msg):

            @throttle(reqs_per_sec=0)
            def f2() -> None:
                pass

        # the following are valid
        @throttle(reqs_per_sec=0.1)
        def f3() -> None:
            pass

        @throttle(reqs_per_sec=1)
        def f4() -> None:
            pass

        @throttle(reqs_per_sec=1.1)
        def f5() -> None:
            pass

    @staticmethod
    def test_pie_bucket_size_args() -> None:
        """test_throttle using bucket_size arguments."""
        ################################################################
        # bad bucket_size
        ################################################################
        ml_error_msg = re.escape(
            "1 validation error for throttle\nbucket_size\n  "
            "Input should be greater than or equal to 1 "
            "[type=greater_than_equal, input_value=-1, input_type=int]",
        )
        with pytest.raises(ValidationError, match=ml_error_msg):

            @throttle(bucket_size=-1)
            def f7() -> None:
                pass

        ml_error_msg = re.escape(
            "1 validation error for throttle\nbucket_size\n  "
            "Input should be greater than or equal to 1 "
            "[type=greater_than_equal, input_value=0, input_type=int]",
        )
        with pytest.raises(ValidationError, match=ml_error_msg):

            @throttle(reqs_per_sec=1, bucket_size=0)
            def f8() -> None:
                pass

        ml_error_msg = re.escape(
            "1 validation error for throttle\nbucket_size\n  "
            "Input should be greater than or equal to 1 "
            "[type=greater_than_equal, input_value=0.3, input_type=float]",
        )
        with pytest.raises(ValidationError, match=ml_error_msg):

            @throttle(reqs_per_sec=1, bucket_size=0.3)
            def f9() -> None:
                pass

        # the following are valid
        @throttle(bucket_size=1)
        def f10() -> None:
            pass

        @throttle(bucket_size=1.1)
        def f11() -> None:
            pass

    @staticmethod
    def test_pie_convert_to_async_args() -> None:  # ruff: ignore[complex-structure]
        """test_throttle using convert_to_async arguments."""
        ################################################################
        # bad convert_to_async
        ################################################################
        ml_error_msg = re.escape(
            "1 validation error for throttle\nconvert_to_async\n  "
            "Input should be a valid boolean, unable to interpret input "
            "[type=bool_parsing, input_value='blue', input_type=str]",
        )
        with pytest.raises(ValidationError, match=ml_error_msg):

            @throttle(convert_to_async="blue")  # type: ignore [call-overload, untyped-decorator]
            def f12() -> None:
                pass

        ml_error_msg = re.escape(
            "1 validation error for throttle\nconvert_to_async\n  "
            "Input should be a valid boolean, unable to interpret input "
            "[type=bool_parsing, input_value=2, input_type=int]",
        )
        with pytest.raises(ValidationError, match=ml_error_msg):

            @throttle(convert_to_async=2)  # type: ignore [call-overload, untyped-decorator]
            def f13() -> None:
                pass

        # the following are valid
        @throttle(convert_to_async=True)
        def f14() -> None:
            pass

        @throttle(convert_to_async=False)
        def f15() -> None:
            pass

        @throttle(convert_to_async="True")  # type: ignore [call-overload, untyped-decorator]
        def f16() -> None:
            pass

        @throttle(convert_to_async="False")  # type: ignore [call-overload, untyped-decorator]
        def f17() -> None:
            pass

        @throttle(convert_to_async=1)  # type: ignore [call-overload, untyped-decorator]
        def f18() -> None:
            pass

        @throttle(convert_to_async=0)  # type: ignore [call-overload, untyped-decorator]
        def f19() -> None:
            pass

        @throttle(convert_to_async="yes")  # type: ignore [call-overload, untyped-decorator]
        def f20() -> None:
            pass

        @throttle(convert_to_async="no")  # type: ignore [call-overload, untyped-decorator]
        def f21() -> None:
            pass

        my_ans = True

        @throttle(convert_to_async=my_ans)
        def f22() -> None:
            pass


########################################################################
# TestThrottleDecoratorErrors class
########################################################################
class TestThrottleDecoratorRequestErrors:
    """TestThrottleDecoratorErrors class."""

    @staticmethod
    def test_pie_throttle_request_errors(
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """test_throttle using request failure.

        Args:
            caplog: pytest fixture to capture log output

        """
        log_ver = LogVer(log_name=__name__)
        logging.getLogger("asyncio").setLevel(logging.WARNING)
        alpha_call_seq = (
            "test_throttle.py::TestThrottleDecoratorRequestErrors"
            ".test_pie_throttle_request_errors"
        )
        log_ver.add_call_seq(name="alpha", seq=alpha_call_seq)
        ################################################################
        # sync request failure
        ################################################################
        log_msg = "Exception in pure sync context for 'f1': division by zero"
        log_ver.add_pattern(
            log_name="scottbrian_throttle.throttle_blocks",
            level=logging.DEBUG,
            pattern=log_msg,
        )

        @throttle(reqs_per_sec=1)
        def f1() -> None:
            ans = 42 / 0
            print(f"{ans=}")

        with pytest.raises(ZeroDivisionError):
            f1()

        ################################################################
        # sync_lb request failure
        ################################################################
        log_msg = "Exception in pure sync context for 'f2': division by zero"
        log_ver.add_pattern(
            log_name="scottbrian_throttle.throttle_blocks",
            level=logging.DEBUG,
            pattern=log_msg,
        )

        @throttle(reqs_per_sec=1, bucket_size=2)
        def f2() -> None:
            ans = 42 / 0
            print(f"{ans=}")

        with pytest.raises(ZeroDivisionError):
            f2()

        ################################################################
        # sync to async to_thread request failure
        ################################################################
        log_msg = "Exception in sync to async to_thread for 'f3': division by zero"
        log_ver.add_pattern(
            log_name="scottbrian_throttle.throttle_blocks",
            level=logging.DEBUG,
            pattern=log_msg,
        )

        @throttle(reqs_per_sec=1, convert_to_async=True)
        def f3() -> None:
            ans = 42 / 0
            print(f"{ans=}")

        with pytest.raises(ZeroDivisionError):
            asyncio.run(f3())

        ################################################################
        # sync to async to_thread lb request failure
        ################################################################
        log_msg = "Exception in sync to async to_thread for 'f4': division by zero"
        log_ver.add_pattern(
            log_name="scottbrian_throttle.throttle_blocks",
            level=logging.DEBUG,
            pattern=log_msg,
        )

        @throttle(reqs_per_sec=1, bucket_size=2, convert_to_async=True)
        def f4() -> None:
            ans = 42 / 0
            print(f"{ans=}")

        with pytest.raises(ZeroDivisionError):
            asyncio.run(f4())

        ################################################################
        # async context request failure
        ################################################################
        log_msg = "Exception in async context for 'f5': division by zero"
        log_ver.add_pattern(
            log_name="scottbrian_throttle.throttle_blocks",
            level=logging.DEBUG,
            pattern=log_msg,
        )

        @throttle(reqs_per_sec=1)
        async def f5() -> None:  # ruff: ignore[unused-async]
            ans = 42 / 0
            print(f"{ans=}")

        with pytest.raises(ZeroDivisionError):
            asyncio.run(f5())

        ################################################################
        # async context lb request failure
        ################################################################
        log_msg = "Exception in async context for 'f6': division by zero"
        log_ver.add_pattern(
            log_name="scottbrian_throttle.throttle_blocks",
            level=logging.DEBUG,
            pattern=log_msg,
        )

        @throttle(reqs_per_sec=1, bucket_size=2)
        async def f6() -> None:  # ruff: ignore[unused-async]
            ans = 42 / 0
            print(f"{ans=}")

        with pytest.raises(ZeroDivisionError):
            asyncio.run(f6())

        match_results = log_ver.get_match_results(caplog=caplog)
        log_ver.print_match_results(match_results)
        log_ver.verify_match_results(match_results)

    ####################################################################
    # test_sentry_capture_exception
    ####################################################################
    @staticmethod
    def test_sentry_capture_exception() -> None:
        """Test sentry_sdk.capture_exception across contexts."""
        with patch("sentry_sdk.capture_exception") as mock_capture:
            # 1. Sync context

            exc_msg = "sync error"

            @throttle(reqs_per_sec=1)
            def f_sync() -> None:
                raise ValueError(exc_msg)

            with pytest.raises(ValueError, match=exc_msg) as exc_info_sync:
                f_sync()

            mock_capture.assert_called_with(exc_info_sync.value)

            # 2. Sync converted to async (to_thread) context
            mock_capture.reset_mock()

            @throttle(reqs_per_sec=1, convert_to_async=True)
            def f_to_thread() -> None:
                exc_msg = "to_thread error"
                raise RuntimeError(exc_msg)

            with pytest.raises(RuntimeError) as exc_info_to_thread:
                asyncio.run(f_to_thread())

            mock_capture.assert_called_with(exc_info_to_thread.value)

            # 3. Pure async context
            mock_capture.reset_mock()

            @throttle(reqs_per_sec=1)
            async def f_async() -> None:  # ruff: ignore[unused-async]
                exc_msg = "async error"
                raise KeyError(exc_msg)

            with pytest.raises(KeyError) as exc_info_async:
                asyncio.run(f_async())

            mock_capture.assert_called_with(exc_info_async.value)

    ####################################################################
    # define test_sentry_import_error
    ####################################################################
    @staticmethod
    def test_sentry_import_error() -> None:
        """Test graceful fallback when sentry_sdk is not installed."""
        with patch.dict("sys.modules", {"sentry_sdk": None}):
            # Verify exception is still raised properly in sync context

            @throttle(reqs_per_sec=1)
            def f_sync() -> None:
                _ = 1 / 0

            with pytest.raises(ZeroDivisionError):
                f_sync()

            # Verify exception in to_thread context

            @throttle(reqs_per_sec=1, convert_to_async=True)
            def f_to_thread() -> None:
                _ = 1 / 0

            with pytest.raises(ZeroDivisionError):
                asyncio.run(f_to_thread())

            # Verify exception in async context

            @throttle(reqs_per_sec=1)
            async def f_async() -> None:  # ruff: ignore[unused-async]
                _ = 1 / 0

            with pytest.raises(ZeroDivisionError):
                asyncio.run(f_async())

    ####################################################################
    # test_capture_apm_error_structured_logging_extra
    ####################################################################
    @staticmethod
    def test_capture_apm_error_structured_logging_extra(
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Test structured logging extra fields attached by APM capture.

        Args:
            caplog: pytest fixture to capture log output

        """
        caplog.set_level(logging.DEBUG)

        exc_msg = "structured logging test"

        @throttle(reqs_per_sec=2, bucket_size=1)
        def f_extra() -> None:
            raise ValueError(exc_msg)

        with pytest.raises(ValueError, match=exc_msg):
            f_extra()

        matched_records = [
            r
            for r in caplog.records
            if r.name == "scottbrian_throttle.throttle_blocks"
            and "structured logging test" in r.getMessage()
        ]
        assert len(matched_records) == 1
        record = matched_records[0]
        assert record.function_name == "f_extra"  # type: ignore [attr-defined]
        assert record.throttle_delay >= 0.0  # type: ignore [attr-defined]
        assert record.exc_info is not None


########################################################################
# TestThrottle class
########################################################################
class TestThrottle:
    """Class TestThrottle.

    The following section tests each combination of arguments to the
    throttle.

    For the decorator, there are three styles of decoration (using pie,
    calling with the function as the first parameter, and calling the
    decorator with the function specified after the call. This test is
    especially useful to ensure that the type hints are working
    correctly, and that python accepts all combinations.

    The non-decorator cases will be simpler.


    """

    ####################################################################
    # test_throttle_establish_base_intervals
    ####################################################################
    @pytest.mark.parametrize("throttle_mode_arg", tuple(RunMode))
    @pytest.mark.parametrize("thread_count_arg", tuple(ThreadCount))
    def test_throttle_establish_base_intervals(
        self,
        throttle_mode_arg: RunMode,
        thread_count_arg: ThreadCount,
        path_interval_metrics: PathIntervalMetrics,
    ) -> None:
        """Method to start throttle tests.

        Args:
            throttle_mode_arg: sync or async
            path_interval_metrics: zero delay intervals and metrics

        """
        send_interval = 0.0
        num_reqs_to_do = 256
        bucket_size = num_reqs_to_do * max(1, thread_count_arg.value)
        self.throttle_router(
            reqs_per_sec=1,
            throttle_mode=throttle_mode_arg,
            bucket_size=bucket_size,
            send_interval=send_interval,
            request_style=RequestStyle.NO_ARGS,
            num_reqs_to_do=num_reqs_to_do,
            establish_intervals=True,
            path_interval_metrics=path_interval_metrics,
            thread_count=thread_count_arg,
        )

    ####################################################################
    # test_throttle_args_style
    ####################################################################
    @pytest.mark.parametrize("throttle_mode_arg", tuple(RunMode))
    @pytest.mark.parametrize("request_style_arg", tuple(RequestStyle))
    def test_throttle_args_style(
        self,
        throttle_mode_arg: RunMode,
        request_style_arg: RequestStyle,
        path_interval_metrics: PathIntervalMetrics,
    ) -> None:
        """Method to start throttle tests.

        Args:
            throttle_mode_arg: sync or async
            request_style_arg: chooses function args mix
            test_intervals_state: intervals for zero delay paths

        """
        # gc.disable()
        send_interval = 0.0
        self.throttle_router(
            reqs_per_sec=1,
            throttle_mode=throttle_mode_arg,
            bucket_size=1,
            send_interval=send_interval,
            request_style=request_style_arg,
            path_interval_metrics=path_interval_metrics,
        )
        # gc.enable()

    ####################################################################
    # test_throttle_multi_threads1
    ####################################################################
    @pytest.mark.parametrize("throttle_mode_arg", tuple(RunMode))
    # See conftest for additional parametrized args
    def test_throttle_multi_threads1(
        self,
        throttle_mode_arg: RunMode,
        thread_count_1_arg: ThreadCount,
        reqs_per_sec_arg: float,
        bucket_size_arg: float,
        send_interval_mult_arg: float,
        path_interval_metrics: PathIntervalMetrics,
    ) -> None:
        """Method to start throttle tests.

        Args:
            throttle_mode_arg: choose whether sync or async
            thread_count_1_arg: number of threads to start
            reqs_per_sec_arg: number of requests per second from fixture
            bucket_size_arg: bucket size for throttle
            send_interval_mult_arg: interval between each send of a
                                      request
            test_intervals_state: set of zero delay intervals

        """
        send_interval = (1 / reqs_per_sec_arg) * send_interval_mult_arg
        logger.debug(
            f"test_throttle_multi_threads1 entered: {str(throttle_mode_arg)=}, "
            f"{thread_count_1_arg=}, {reqs_per_sec_arg=}, {bucket_size_arg=}, "
            f"{send_interval_mult_arg=}, {send_interval=}",
        )
        self.throttle_router(
            reqs_per_sec=reqs_per_sec_arg,
            throttle_mode=throttle_mode_arg,
            bucket_size=bucket_size_arg,
            send_interval=send_interval,
            request_style=RequestStyle.POS_1,
            thread_count=thread_count_1_arg,
            num_reqs_to_do=8,
            path_interval_metrics=path_interval_metrics,
        )

    ####################################################################
    # test_throttle_multi_threads2
    ####################################################################
    @pytest.mark.parametrize("throttle_mode_arg", tuple(RunMode))
    # See conftest for additional parametrized args
    def test_throttle_multi_threads2(
        self,
        throttle_mode_arg: RunMode,
        thread_count_2_arg: ThreadCount,
        reqs_per_sec_arg: float,
        bucket_size_arg: float,
        send_interval_mult_arg: float,
        path_interval_metrics: PathIntervalMetrics,
    ) -> None:
        """Method to start throttle tests.

        Args:
            throttle_mode_arg: choose whether sync or async
            thread_count_2_arg: number of threads to start
            reqs_per_sec_arg: number of requests per second from fixture
            bucket_size_arg: bucket size for throttle
            send_interval_mult_arg: interval between each send of a
                                      request
            test_intervals_state: set of zero delay intervals

        """
        send_interval = (1 / reqs_per_sec_arg) * send_interval_mult_arg
        self.throttle_router(
            reqs_per_sec=reqs_per_sec_arg,
            throttle_mode=throttle_mode_arg,
            bucket_size=bucket_size_arg,
            send_interval=send_interval,
            request_style=RequestStyle.POS_1,
            thread_count=thread_count_2_arg,
            num_reqs_to_do=16,
            path_interval_metrics=path_interval_metrics,
        )

    ####################################################################
    # build_intervals
    ####################################################################
    @staticmethod
    def build_intervals(
        send_interval: float = 0.0,
        num_reqs_to_do: int = 16,
        establish_intervals: bool = False,
    ) -> list[float]:
        """Build the list of send intervals.

        Args:
            send_interval: the interval between sends
            num_reqs_to_do: number of requests to do
            establish_intervals: if True, make all intervals 0

        Returns:
            a list of send intervals

        """
        if establish_intervals:
            return [0.0] * num_reqs_to_do

        # the first send interval is always 0.0
        # the remaining are the same value send_interval passed in
        intervals = [0.0] + [send_interval] * (num_reqs_to_do // 2 - 1)

        # the second half are random values
        for _ in range(num_reqs_to_do // 2):
            intervals.append(send_interval * (random.random() * 2))  # ruff: ignore[suspicious-non-cryptographic-random-usage]

        return intervals

    ##################################################################
    # throttle_router
    ##################################################################
    def throttle_router(
        self,
        *,
        reqs_per_sec: float,
        throttle_mode: RunMode,
        bucket_size: float,
        send_interval: float,
        request_style: RequestStyle,
        path_interval_metrics: PathIntervalMetrics,
        thread_count: ThreadCount = ThreadCount.ZERO,
        num_reqs_to_do: int = 8,
        establish_intervals: bool = False,
    ) -> None:
        """Create the throttle and validator and start the tests.

        Args:
            reqs_per_sec: number of requests per second
            throttle_mode: async or sync
            bucket_size: threshold used with sync leaky bucket algo
            send_interval: interval between each send of a request
            request_style: chooses function args mix
            thread_count: number of threads to issue requests
            num_reqs_to_do: number of requests to do per thread
            establish_intervals: If True, make all send intervals and
                targ delay intervals 0
            path_interval_metrics: intervals to use for zero delay paths

        """
        logger.debug(
            f"throttle_router entered: {reqs_per_sec=}, {str(throttle_mode)=},"
            f"{bucket_size=}, {send_interval=}, {request_style=}, {thread_count=} ",
        )
        ################################################################
        # get send interval list
        ################################################################
        send_intervals = self.build_intervals(
            send_interval, num_reqs_to_do, establish_intervals
        )
        targ_delay_intervals = self.build_intervals(
            send_interval, num_reqs_to_do, establish_intervals
        )
        if thread_count.value > 1:
            num_reqs_to_do *= thread_count.value

        ################################################################
        # set sync_convert
        ################################################################
        sync_convert = bool(throttle_mode == RunMode.SYNC_CONVERT)
        ##############################################################
        # Instantiate Throttle
        ##############################################################
        a_throttle = Throttle(
            reqs_per_sec=reqs_per_sec,
            bucket_size=bucket_size,
            convert_to_async=sync_convert,
            name="test_name",
        )

        ################################################################
        # Instantiate Request Validator
        ################################################################
        request_validator = RequestValidator(
            reqs_per_sec=reqs_per_sec,
            throttle_mode=throttle_mode,
            bucket_size=bucket_size,
            total_num_requests=num_reqs_to_do,
            send_interval=send_interval,
            send_intervals=send_intervals,
            t_throttle=a_throttle,
            thread_count=thread_count,
            establish_intervals=establish_intervals,
            path_interval_metrics=path_interval_metrics,
        )

        ################################################################
        # pauser for 3 seconds to avoid extra time in second request
        ################################################################
        pauser = Pauser()
        pauser.pause(3)

        if thread_count.value == 0:
            logger.debug("throttle_router making requests")
            self.make_reqs(request_validator, request_style, targ_delay_intervals)
            logger.debug("throttle_router validating series")
        elif throttle_mode == RunMode.SYNC:
            logger.debug("throttle_router creating threads")
            with concurrent.futures.ThreadPoolExecutor() as executor:
                _ = [
                    executor.submit(
                        self.make_multi_reqs,
                        request_validator,
                        send_intervals,
                        targ_delay_intervals,
                        thread_idx,
                    )
                    for thread_idx in range(thread_count.value)
                ]
        else:
            logger.debug("throttle_router running asyncio tasks")

            async def main_loop() -> None:
                async with asyncio.TaskGroup() as tg:
                    results = [
                        tg.create_task(
                            self.async_make_multi_reqs(
                                request_validator,
                                send_intervals,
                                targ_delay_intervals,
                                thread_idx,
                            ),
                        )
                        for thread_idx in range(thread_count.value)
                    ]
                logger.debug(
                    "throttle_router asyncio results: "
                    f"{[result.result() for result in results]}",
                )

            asyncio.run(main_loop())

        logger.debug("throttle_router validating series")
        request_validator.validate_series()

        logger.debug("throttle_router exiting")

    ####################################################################
    # make_reqs
    ####################################################################
    @staticmethod
    def make_reqs(
        request_validator: RequestValidator,
        request_style: RequestStyle,
        targ_delay_intervals: list[float],
    ) -> None:
        """Make the requests.

        Args:
            request_validator: the validator for the reqs
            request_style: determine the args to pass
            targ_delay_intervals: delay intervals for target

        """
        pauser = Pauser()
        throttle_mode = request_validator.throttle_mode

        call_args: str

        if throttle_mode == RunMode.SYNC:
            send_req = "request_validator.t_throttle.sync_send_request"
        else:
            send_req = "request_validator.t_throttle.async_send_request"

        if throttle_mode in {RunMode.SYNC, RunMode.SYNC_CONVERT}:
            targ_prefix = ""
        else:
            targ_prefix = "async_"

        req_style_map: dict[RequestStyle, str] = {
            RequestStyle.NO_ARGS: ")",
            RequestStyle.POS_1: ", idx)",
            RequestStyle.POS_2: ", idx, request_validator.reqs_per_sec)",
            RequestStyle.KW_1: ", req_id=idx)",
            RequestStyle.KW_2: ", req_id=idx, "
            "send_interval=request_validator.send_interval)",
            RequestStyle.POS_1_KW_1: ", idx, "
            "send_interval=request_validator.send_interval,)",
            RequestStyle.POS_2_KW_2: ", idx, "
            "request_validator.reqs_per_sec, "
            "bucket_size=request_validator.bucket_size, "
            "send_interval=request_validator.send_interval,)",
        }

        call_args = (
            f"{send_req}(request_validator.{targ_prefix}"
            f"request{request_style.value}b{req_style_map[request_style]}"
        )

        for idx, s_interval in enumerate(request_validator.send_intervals):
            request_item = RequestItem(
                req_id=idx,
                throttle_mode=throttle_mode,
                target_delay_time_ns=targ_delay_intervals[idx] * SECS_2_NS,
            )
            request_item.create_times.actual_time_ns = perf_counter_ns()

            if s_interval > 0.0:
                request_item.pause_delay_ns = s_interval * SECS_2_NS
                if throttle_mode == RunMode.SYNC:
                    pauser.pause(s_interval)
                else:
                    asyncio.run(asyncio.sleep(s_interval))
            request_item.start_times.actual_time_ns = perf_counter_ns()
            request_validator.request_deque.appendleft(request_item)
            if throttle_mode == RunMode.SYNC:
                rc = eval(call_args)  # ruff: ignore[suspicious-eval-usage]
            else:
                rc = asyncio.run(eval(call_args))  # ruff: ignore[suspicious-eval-usage]

            request_item.target_return_times.actual_time_ns = perf_counter_ns()
            exp_rc = idx
            assert rc == exp_rc

    ####################################################################
    # make_multi_reqs
    ####################################################################
    @staticmethod
    def make_multi_reqs(
        request_validator: RequestValidator,
        send_intervals: list[float],
        targ_delay_intervals: list[float],
        thread_idx: int,
    ) -> None:
        """Make the requests.

        Args:
            request_validator: the validator for the reqs
            send_intervals: the intervals for the requests
            targ_delay_intervals: delay intervals for target
            thread_idx: index of thread

        """
        pauser = Pauser()
        a_throttle = request_validator.t_throttle
        throttle_mode = request_validator.throttle_mode

        for idx, s_interval in enumerate(send_intervals):
            create_time = perf_counter_ns()
            request_item = RequestItem(
                req_id=idx,
                thread_idx=thread_idx,
                throttle_mode=throttle_mode,
                target_delay_time_ns=targ_delay_intervals[idx] * SECS_2_NS,
            )
            request_item.create_times.actual_time_ns = create_time

            if s_interval > 0.0:
                request_item.pause_delay_ns = s_interval * SECS_2_NS
                pauser.pause(s_interval)
            request_item.start_times.actual_time_ns = perf_counter_ns()

            _ = a_throttle.sync_send_request(
                request_validator.request0c,
                request_item=request_item,
            )

            request_item.target_return_times.actual_time_ns = perf_counter_ns()

    ####################################################################
    # async_make_multi_reqs
    ####################################################################
    @staticmethod
    async def async_make_multi_reqs(
        request_validator: RequestValidator,
        send_intervals: list[float],
        targ_delay_intervals: list[float],
        thread_idx: int,
    ) -> None:
        """Make the requests.

        Args:
            request_validator: the validator for the reqs
            send_intervals: the request send intervals
            targ_delay_intervals: delay intervals for target
            thread_idx: index of thread for the requests

        """
        a_throttle = request_validator.t_throttle
        throttle_mode = request_validator.throttle_mode

        for idx, s_interval in enumerate(send_intervals):
            create_time = perf_counter_ns()
            request_item = RequestItem(
                req_id=idx,
                thread_idx=thread_idx,
                throttle_mode=throttle_mode,
                target_delay_time_ns=targ_delay_intervals[idx] * SECS_2_NS,
            )
            request_item.create_times.actual_time_ns = create_time

            if s_interval > 0.0:
                request_item.pause_delay_ns = s_interval * SECS_2_NS
                await asyncio.sleep(s_interval)

            request_item.start_times.actual_time_ns = perf_counter_ns()

            if throttle_mode == RunMode.SYNC_CONVERT:
                await a_throttle.async_send_request(
                    request_validator.request0c,
                    request_item=request_item,
                )
            else:
                await a_throttle.async_send_request(
                    request_validator.async_request0c,
                    request_item=request_item,
                )

            request_item.target_return_times.actual_time_ns = perf_counter_ns()


########################################################################
# TestThrottle class
########################################################################
class TestPieThrottle:
    """Class TestPieThrottle."""

    ################################################################
    # get_targ
    ################################################################
    @staticmethod
    def get_targ(  # ruff: ignore[complex-structure, too-many-statements]
        *,
        request_style: RequestStyle,
        throttle_mode: RunMode,
        reqs_per_sec: float,
        request_validator: RequestValidator,
    ) -> (
        FuncWithThrottleAttr[Callable[P, R]]
        | FuncWithThrottleAttr[Callable[P, Coroutine[Any, Any, R]]]
    ):

        ################################################################
        # set convert_to_sync
        ################################################################
        convert_to_sync = bool(throttle_mode == RunMode.SYNC_CONVERT)

        ################################################################
        # f0
        ################################################################
        @throttle(reqs_per_sec=reqs_per_sec)
        async def async_f0() -> int:
            request_item = request_validator.set_idx_and_times()
            if request_item.target_delay_time_ns > 0:
                await asyncio.sleep(request_item.target_delay_time_ns * NS_2_SECS)
            return request_item.req_id + 42 + 0

        @throttle(reqs_per_sec=reqs_per_sec, convert_to_async=convert_to_sync)
        def f0() -> int:
            request_item = request_validator.set_idx_and_times()
            if request_item.target_delay_time_ns > 0:
                Pauser().pause_ns(request_item.target_delay_time_ns)
            return request_item.req_id + 42 + 0

        ################################################################
        # f1
        ################################################################
        @throttle(reqs_per_sec=reqs_per_sec)
        async def async_f1(req_id: int) -> int:
            request_item = request_validator.set_idx_and_times()
            assert req_id == request_item.req_id
            if request_item.target_delay_time_ns > 0:
                await asyncio.sleep(request_item.target_delay_time_ns * NS_2_SECS)
            return request_item.req_id + 42 + 1

        @throttle(reqs_per_sec=reqs_per_sec, convert_to_async=convert_to_sync)
        def f1(req_id: int) -> int:
            request_item = request_validator.set_idx_and_times()
            assert req_id == request_item.req_id
            if request_item.target_delay_time_ns > 0:
                Pauser().pause_ns(request_item.target_delay_time_ns)
            return request_item.req_id + 42 + 1

        ################################################################
        # f2
        ################################################################
        @throttle(reqs_per_sec=reqs_per_sec)
        async def async_f2(req_id: int, reqs_per_sec: float) -> int:
            request_item = request_validator.set_idx_and_times()
            assert req_id == request_item.req_id
            assert reqs_per_sec == request_validator.reqs_per_sec
            if request_item.target_delay_time_ns > 0:
                await asyncio.sleep(request_item.target_delay_time_ns * NS_2_SECS)
            return request_item.req_id + 42 + 2

        @throttle(reqs_per_sec=reqs_per_sec, convert_to_async=convert_to_sync)
        def f2(req_id: int, reqs_per_sec: float) -> int:
            request_item = request_validator.set_idx_and_times()
            assert req_id == request_item.req_id
            assert reqs_per_sec == request_validator.reqs_per_sec
            if request_item.target_delay_time_ns > 0:
                Pauser().pause_ns(request_item.target_delay_time_ns)
            return request_item.req_id + 42 + 2

        ################################################################
        # f3
        ################################################################
        @throttle(reqs_per_sec=reqs_per_sec)
        async def async_f3(*, req_id: int) -> int:
            request_item = request_validator.set_idx_and_times()
            assert req_id == request_item.req_id
            if request_item.target_delay_time_ns > 0:
                await asyncio.sleep(request_item.target_delay_time_ns * NS_2_SECS)
            return request_item.req_id + 42 + 3

        @throttle(reqs_per_sec=reqs_per_sec, convert_to_async=convert_to_sync)
        def f3(*, req_id: int) -> int:
            request_item = request_validator.set_idx_and_times()
            assert req_id == request_item.req_id
            if request_item.target_delay_time_ns > 0:
                Pauser().pause_ns(request_item.target_delay_time_ns)
            return request_item.req_id + 42 + 3

        ################################################################
        # f4
        ################################################################
        @throttle(reqs_per_sec=reqs_per_sec)
        async def async_f4(*, req_id: int, interval: float) -> int:
            request_item = request_validator.set_idx_and_times()
            assert req_id == request_item.req_id
            assert interval * SECS_2_NS == request_item.pause_delay_ns
            if request_item.target_delay_time_ns > 0:
                await asyncio.sleep(request_item.target_delay_time_ns * NS_2_SECS)
            return request_item.req_id + 42 + 4

        @throttle(reqs_per_sec=reqs_per_sec, convert_to_async=convert_to_sync)
        def f4(*, req_id: int, interval: float) -> int:
            request_item = request_validator.set_idx_and_times()
            assert req_id == request_item.req_id
            assert interval * SECS_2_NS == request_item.pause_delay_ns
            if request_item.target_delay_time_ns > 0:
                Pauser().pause_ns(request_item.target_delay_time_ns)
            return request_item.req_id + 42 + 4

        ################################################################
        # f5
        ################################################################
        @throttle(reqs_per_sec=reqs_per_sec)
        async def async_f5(req_id: int, *, interval: float) -> int:
            request_item = request_validator.set_idx_and_times()
            assert req_id == request_item.req_id
            assert interval * SECS_2_NS == request_item.pause_delay_ns
            if request_item.target_delay_time_ns > 0:
                await asyncio.sleep(request_item.target_delay_time_ns * NS_2_SECS)
            return request_item.req_id + 42 + 5

        @throttle(reqs_per_sec=reqs_per_sec, convert_to_async=convert_to_sync)
        def f5(req_id: int, *, interval: float) -> int:
            request_item = request_validator.set_idx_and_times()
            assert req_id == request_item.req_id
            assert interval * SECS_2_NS == request_item.pause_delay_ns
            if request_item.target_delay_time_ns > 0:
                Pauser().pause_ns(request_item.target_delay_time_ns)
            return request_item.req_id + 42 + 5

        ################################################################
        # f6
        ################################################################
        @throttle(reqs_per_sec=reqs_per_sec)
        async def async_f6(
            req_id: int,
            reqs_per_sec: float,
            *,
            bucket_size: float,
            interval: float,
        ) -> int:
            request_item = request_validator.set_idx_and_times()
            assert req_id == request_item.req_id
            assert reqs_per_sec == request_validator.reqs_per_sec
            assert bucket_size == request_validator.bucket_size
            assert interval * SECS_2_NS == request_item.pause_delay_ns
            if request_item.target_delay_time_ns > 0:
                await asyncio.sleep(request_item.target_delay_time_ns * NS_2_SECS)
            return request_item.req_id + 42 + 6

        @throttle(reqs_per_sec=reqs_per_sec, convert_to_async=convert_to_sync)
        def f6(
            req_id: int,
            reqs_per_sec: float,
            *,
            bucket_size: float,
            interval: float,
        ) -> int:

            request_item = request_validator.set_idx_and_times()
            assert req_id == request_item.req_id
            assert reqs_per_sec == request_validator.reqs_per_sec
            assert bucket_size == request_validator.bucket_size
            assert interval * SECS_2_NS == request_item.pause_delay_ns
            if request_item.target_delay_time_ns > 0:
                Pauser().pause_ns(request_item.target_delay_time_ns)
            return request_item.req_id + 42 + 6

        if throttle_mode == RunMode.ASYNC:
            return cast(
                "FuncWithThrottleAttr[Callable[P, Coroutine[Any, Any, R]]]",
                eval(f"async_f{request_style.value}"),  # ruff: ignore[suspicious-eval-usage]
            )
        return cast(
            "FuncWithThrottleAttr[Callable[P, R]]",
            eval(f"f{request_style.value}"),  # ruff: ignore[suspicious-eval-usage]
        )

    ####################################################################
    # test_pie_throttle_args_style
    ####################################################################
    @pytest.mark.parametrize("throttle_mode_arg", tuple(RunMode))
    @pytest.mark.parametrize("request_style_arg", tuple(RequestStyle))
    def test_pie_throttle_args_style(
        self,
        throttle_mode_arg: RunMode,
        request_style_arg: RequestStyle,
        path_interval_metrics: PathIntervalMetrics,
    ) -> None:
        """Method to start throttle tests.

        Args:
            throttle_mode_arg: sync or async
            request_style_arg: chooses which function args to use
            test_intervals_state: set of zero delay intervals

        """
        ################################################################
        # Instantiate Request Validator
        ################################################################
        pauser = Pauser()
        reqs_per_sec_arg = 4
        send_interval = 0.1

        ################################################################
        # get send interval list
        ################################################################
        num_reqs_to_do = 16
        send_intervals = TestThrottle.build_intervals(
            send_interval,
            num_reqs_to_do,
        )

        targ_delay_intervals = TestThrottle.build_intervals(
            send_interval,
            num_reqs_to_do,
        )

        ################################################################
        # Instantiate the validator
        ################################################################
        request_validator = RequestValidator(
            reqs_per_sec=reqs_per_sec_arg,
            throttle_mode=throttle_mode_arg,
            bucket_size=1,
            total_num_requests=num_reqs_to_do,
            send_interval=send_interval,
            send_intervals=send_intervals,
            path_interval_metrics=path_interval_metrics,
        )

        ################################################################
        # Get the target function
        ################################################################
        target_func: (
            FuncWithThrottleAttr[Callable[..., int]]
            | FuncWithThrottleAttr[Callable[..., Coroutine[Any, Any, int]]]
        ) = self.get_targ(
            request_style=request_style_arg,
            throttle_mode=throttle_mode_arg,
            reqs_per_sec=reqs_per_sec_arg,
            request_validator=request_validator,
        )
        request_validator.t_throttle = target_func.throttle

        ################################################################
        # Invoke the functions
        ################################################################
        call_args: str

        call_args = f"target_func{req_style_map[request_style_arg][1]}"

        for request_id, s_interval in enumerate(send_intervals):
            request_item = RequestItem(
                req_id=request_id,
                throttle_mode=throttle_mode_arg,
                target_delay_time_ns=targ_delay_intervals[request_id] * SECS_2_NS,
            )
            request_item.create_times.actual_time_ns = perf_counter_ns()

            if s_interval > 0.0:
                request_item.pause_delay_ns = s_interval * SECS_2_NS
                if throttle_mode_arg == RunMode.SYNC:
                    pauser.pause(s_interval)
                else:
                    asyncio.run(asyncio.sleep(s_interval))

            request_item.start_times.actual_time_ns = perf_counter_ns()
            request_validator.request_deque.appendleft(request_item)
            if throttle_mode_arg == RunMode.SYNC:
                rc = eval(call_args)  # ruff: ignore[suspicious-eval-usage]
            else:
                rc = asyncio.run(eval(call_args))  # ruff: ignore[suspicious-eval-usage]

            request_item.target_return_times.actual_time_ns = perf_counter_ns()
            assert rc == eval(req_style_map[request_style_arg][2])  # ruff: ignore[suspicious-eval-usage]

        request_validator.validate_series()  # validate for the series

    ####################################################################
    # test_pie_throttle
    ####################################################################
    @pytest.mark.parametrize("throttle_mode_arg", tuple(RunMode))
    # See conftest for additional parametrized args
    @staticmethod
    def test_pie_throttle(
        throttle_mode_arg: RunMode,
        reqs_per_sec_arg: float,
        bucket_size_arg: float,
        send_interval_mult_arg: float,
        path_interval_metrics: PathIntervalMetrics,
    ) -> None:
        """Method to start throttle tests.

        Args:
            throttle_mode_arg: sync or async
            reqs_per_sec_arg: number of requests per second from fixture
            bucket_size_arg: bucket size for the throttle
            send_interval_mult_arg: interval between each send of a
                                      request
            test_intervals_state: set of zero delay intervals

        """
        ################################################################
        # Instantiate Request Validator
        ################################################################
        pauser = Pauser()
        send_interval = (1 / reqs_per_sec_arg) * send_interval_mult_arg

        ################################################################
        # get send interval list
        ################################################################
        num_reqs_to_do = 16
        send_intervals = TestThrottle.build_intervals(
            send_interval,
            num_reqs_to_do,
        )

        targ_delay_intervals = TestThrottle.build_intervals(
            send_interval,
            num_reqs_to_do,
        )

        ################################################################
        # set sync_convert
        ################################################################
        sync_convert = bool(throttle_mode_arg == RunMode.SYNC_CONVERT)

        ################################################################
        # Decorate functions with throttle
        ################################################################
        @throttle(
            reqs_per_sec=reqs_per_sec_arg,
            bucket_size=bucket_size_arg,
        )
        async def async_f0() -> int:  # ruff: ignore[unused-async]
            a_f0_request_item = request_validator.set_idx_and_times()
            if a_f0_request_item.target_delay_time_ns > 0:
                await asyncio.sleep(a_f0_request_item.target_delay_time_ns * NS_2_SECS)
            return 0

        @throttle(
            reqs_per_sec=reqs_per_sec_arg,
            bucket_size=bucket_size_arg,
            convert_to_async=sync_convert,
        )
        def f0() -> int:
            f0_request_item = request_validator.set_idx_and_times()
            if f0_request_item.target_delay_time_ns > 0:
                Pauser().pause_ns(f0_request_item.target_delay_time_ns)
            return 0

        ################################################################
        # Instantiate the validator
        ################################################################
        if throttle_mode_arg in {RunMode.SYNC, RunMode.SYNC_CONVERT}:
            t_throttle = f0.throttle
        else:
            t_throttle = async_f0.throttle

        request_validator = RequestValidator(
            reqs_per_sec=reqs_per_sec_arg,
            throttle_mode=throttle_mode_arg,
            bucket_size=bucket_size_arg,
            total_num_requests=num_reqs_to_do,
            send_interval=send_interval,
            send_intervals=send_intervals,
            t_throttle=t_throttle,
            path_interval_metrics=path_interval_metrics,
        )
        ################################################################
        # Invoke the functions
        ################################################################
        ################################################################
        # Invoke f0
        ################################################################
        for req_id, s_interval in enumerate(send_intervals):
            request_item = RequestItem(
                req_id=req_id,
                throttle_mode=throttle_mode_arg,
                target_delay_time_ns=targ_delay_intervals[req_id] * SECS_2_NS,
            )
            request_item.create_times.actual_time_ns = perf_counter_ns()

            if s_interval > 0.0:
                request_item.pause_delay_ns = s_interval * SECS_2_NS
                if throttle_mode_arg == RunMode.SYNC:
                    pauser.pause(s_interval)
                else:
                    asyncio.run(asyncio.sleep(s_interval))

            request_item.start_times.actual_time_ns = perf_counter_ns()
            request_validator.request_deque.appendleft(request_item)
            if throttle_mode_arg == RunMode.SYNC:
                rc = f0()
            elif throttle_mode_arg == RunMode.SYNC_CONVERT:
                rc = asyncio.run(f0())
            else:
                rc = asyncio.run(async_f0())

            request_item.target_return_times.actual_time_ns = perf_counter_ns()
            assert rc == 0

        request_validator.validate_series()  # validate for the series

    ####################################################################
    # test_pie_throttle_methods
    ####################################################################
    @pytest.mark.parametrize("throttle_mode_arg", tuple(RunMode))
    @pytest.mark.parametrize("method_type_arg", tuple(MethodType))
    # See conftest for additional parametrized args
    @staticmethod
    def test_pie_throttle_methods(  # ruff: ignore[complex-structure]
        *,
        throttle_mode_arg: RunMode,
        method_type_arg: MethodType,
        reqs_per_sec_2_arg: float,
        bucket_size_arg: float,
        send_interval_mult_arg: float,
        thread_count_3_arg: ThreadCount,
        path_interval_metrics: PathIntervalMetrics,
    ) -> None:
        """Method to start throttle tests.

        Args:
            throttle_mode_arg: sync or async
            method_type_arg: select which method
            reqs_per_sec_2_arg: number of requests per second from fixture
            bucket_size_arg: bucket size for the throttle
            send_interval_mult_arg: interval between each send of a
                                      request
            thread_count_3_arg: number of instances to run
            test_intervals_state: set of zero delay intervals

        """
        ################################################################
        # Instantiate Request Validator
        ################################################################
        send_interval = (1 / reqs_per_sec_2_arg) * send_interval_mult_arg

        ################################################################
        # get send interval list
        ################################################################
        num_reqs_to_do = 16
        send_intervals = TestThrottle.build_intervals(
            send_interval,
            num_reqs_to_do,
        )

        targ_delay_intervals = TestThrottle.build_intervals(
            send_interval,
            num_reqs_to_do,
        )

        # this test case has a restriction that the number of threads to
        # run must be 1 or more
        assert thread_count_3_arg.value > 0
        total_requests = num_reqs_to_do * thread_count_3_arg.value

        ################################################################
        # set sync_convert
        ################################################################
        sync_convert = bool(throttle_mode_arg == RunMode.SYNC_CONVERT)

        ################################################################
        # Decorate methods with throttle
        ################################################################
        class Class0:
            """Class that will have methods with throttle."""

            num_class0: int = 0
            class0_validator: RequestValidator = RequestValidator(
                reqs_per_sec=reqs_per_sec_2_arg,
                throttle_mode=throttle_mode_arg,
                bucket_size=bucket_size_arg,
                total_num_requests=total_requests,
                send_interval=send_interval,
                send_intervals=send_intervals,
                path_interval_metrics=path_interval_metrics,
            )

            ############################################################
            # __init__
            ############################################################
            def __init__(
                self,
                throttle_mode: RunMode,
                thread_idx: int,
            ) -> None:
                """Initialize the class.

                Args:
                    throttle_mode: select sync or async
                    thread_idx: index of thread

                """
                self.thread_idx = thread_idx
                self.validator_lock = threading.Lock()
                self.method_type: MethodType = method_type_arg
                if throttle_mode == RunMode.ASYNC:
                    if method_type_arg == MethodType.INSTANCE:
                        a_throttle = self.async_m0.throttle
                    elif method_type_arg == MethodType.STATIC:
                        a_throttle = self.async_s0.throttle
                    else:
                        a_throttle = self.async_cm0.throttle

                elif method_type_arg == MethodType.INSTANCE:
                    a_throttle = self.m0.throttle
                elif method_type_arg == MethodType.STATIC:
                    a_throttle = self.s0.throttle
                else:
                    a_throttle = self.cm0.throttle

                with self.validator_lock:
                    if Class0.num_class0 == 0:
                        Class0.class0_validator.t_throttle = a_throttle
                        Class0.num_class0 += 1

                self.pauser = Pauser()

            @throttle(
                reqs_per_sec=reqs_per_sec_2_arg,
                bucket_size=bucket_size_arg,
            )
            async def async_m0(self) -> int:  # ruff: ignore[no-self-use]
                request_item = Class0.class0_validator.set_idx_and_times()
                if request_item.target_delay_time_ns > 0:
                    await asyncio.sleep(request_item.target_delay_time_ns * NS_2_SECS)
                return 0

            @throttle(
                reqs_per_sec=reqs_per_sec_2_arg,
                bucket_size=bucket_size_arg,
                convert_to_async=sync_convert,
            )
            def m0(self) -> int:  # ruff: ignore[no-self-use]
                request_item = Class0.class0_validator.set_idx_and_times()
                if request_item.target_delay_time_ns > 0:
                    Pauser().pause_ns(request_item.target_delay_time_ns)
                return 0

            @throttle(
                reqs_per_sec=reqs_per_sec_2_arg,
                bucket_size=bucket_size_arg,
            )
            @staticmethod
            async def async_s0() -> int:
                request_item = Class0.class0_validator.set_idx_and_times()
                if request_item.target_delay_time_ns > 0:
                    await asyncio.sleep(request_item.target_delay_time_ns * NS_2_SECS)
                return 0

            @throttle(
                reqs_per_sec=reqs_per_sec_2_arg,
                bucket_size=bucket_size_arg,
                convert_to_async=sync_convert,
            )
            @staticmethod
            def s0() -> int:
                request_item = Class0.class0_validator.set_idx_and_times()
                if request_item.target_delay_time_ns > 0:
                    Pauser().pause_ns(request_item.target_delay_time_ns)
                return 0

            @throttle(
                reqs_per_sec=reqs_per_sec_2_arg,
                bucket_size=bucket_size_arg,
            )
            @classmethod
            async def async_cm0(cls) -> int:
                request_item = Class0.class0_validator.set_idx_and_times()
                if request_item.target_delay_time_ns > 0:
                    await asyncio.sleep(request_item.target_delay_time_ns * NS_2_SECS)
                return 0

            @throttle(
                reqs_per_sec=reqs_per_sec_2_arg,
                bucket_size=bucket_size_arg,
                convert_to_async=sync_convert,
            )
            @classmethod
            def cm0(cls: Class0) -> int:
                request_item = Class0.class0_validator.set_idx_and_times()
                if request_item.target_delay_time_ns > 0:
                    Pauser().pause_ns(request_item.target_delay_time_ns)
                return 0

            ################################################################
            # invoke_requests
            ################################################################
            def invoke_requests(self) -> None:
                for req_id, s_interval in enumerate(
                    Class0.class0_validator.send_intervals,
                ):
                    ml_request_item = RequestItem(
                        req_id=req_id,
                        thread_idx=self.thread_idx,
                        throttle_mode=Class0.class0_validator.throttle_mode,
                        target_delay_time_ns=targ_delay_intervals[req_id] * SECS_2_NS,
                    )
                    ml_request_item.create_times.actual_time_ns = perf_counter_ns()

                    if throttle_mode_arg == RunMode.SYNC:
                        if s_interval > 0.0:
                            ml_request_item.pause_delay_ns = s_interval * SECS_2_NS
                            self.pauser.pause(s_interval)
                        ml_request_item.start_times.actual_time_ns = perf_counter_ns()
                        Class0.class0_validator.request_deque.appendleft(
                            ml_request_item,
                        )
                        if method_type_arg == MethodType.INSTANCE:
                            rc = self.m0()
                        elif method_type_arg == MethodType.STATIC:
                            rc = self.s0()
                        else:
                            rc = self.cm0()
                        ml_request_item.target_return_times.actual_time_ns = (
                            perf_counter_ns()
                        )
                        assert rc == 0

            ################################################################
            # async_invoke_requests
            ################################################################
            async def async_invoke_requests(self) -> None:
                for req_id, s_interval in enumerate(
                    Class0.class0_validator.send_intervals,
                ):
                    ml_request_item = RequestItem(
                        req_id=req_id,
                        thread_idx=self.thread_idx,
                        throttle_mode=Class0.class0_validator.throttle_mode,
                        target_delay_time_ns=targ_delay_intervals[req_id] * SECS_2_NS,
                    )
                    ml_request_item.create_times.actual_time_ns = perf_counter_ns()
                    if s_interval > 0.0:
                        ml_request_item.pause_delay_ns = s_interval * SECS_2_NS
                        await asyncio.sleep(s_interval)

                    ml_request_item.start_times.actual_time_ns = perf_counter_ns()
                    Class0.class0_validator.request_deque.appendleft(ml_request_item)
                    if throttle_mode_arg == RunMode.SYNC_CONVERT:
                        if method_type_arg == MethodType.INSTANCE:
                            rc = await self.m0()
                        elif method_type_arg == MethodType.STATIC:
                            rc = await self.s0()
                        else:
                            rc = await type(self).cm0()
                    elif method_type_arg == MethodType.INSTANCE:
                        rc = await self.async_m0()
                    elif method_type_arg == MethodType.STATIC:
                        rc = await self.async_s0()
                    else:
                        rc = await type(self).async_cm0()

                    ml_request_item.target_return_times.actual_time_ns = (
                        perf_counter_ns()
                    )
                    assert rc == 0

        ################################################################
        # Instantiate the class and run the threads/tasks
        ################################################################
        class0s = [
            Class0(
                throttle_mode=throttle_mode_arg,
                thread_idx=thread_idx,
            )
            for thread_idx in range(thread_count_3_arg.value)
        ]
        if throttle_mode_arg == RunMode.SYNC:
            with concurrent.futures.ThreadPoolExecutor() as executor:
                executor.map(Class0.invoke_requests, class0s)
        else:

            async def main_loop() -> None:
                tasks = [
                    asyncio.create_task(class0.async_invoke_requests())
                    for class0 in class0s
                ]
                await asyncio.gather(*tasks)

            asyncio.run(main_loop())

        Class0.class0_validator.validate_series()


########################################################################
# formatted_time_str
########################################################################
def formatted_time_str(raw_time: float) -> str:
    """Format a time for log output.

    Args:
        raw_time: the time that is to be formatted

    Returns:
        Formatted time.

    """
    return (
        time.strftime("%H:%M:%S", time.localtime(raw_time))
        + (f"{raw_time % 1:.9f}")[1:6]
    )


########################################################################
# formatted_interval_str
########################################################################
def formatted_interval_str(raw_interval: float) -> str:
    """Format an interval time for log output.

    Args:
        raw_interval: the interval time that is to be formatted

    Returns:
        Formatted time.

    """
    return (
        time.strftime("%S", time.localtime(raw_interval))
        + (f"{raw_interval % 1:.9f}")[1:6]
    )


########################################################################
# TestThrottleShutdown
########################################################################
class TestThrottleMisc:
    """Class TestThrottleMisc."""

    ####################################################################
    # test_get_interval_secs
    ####################################################################
    # See conftest for reqs_per_sec_arg parametrized arg
    @staticmethod
    def test_get_interval_secs(reqs_per_sec_arg: float) -> None:
        """Method to test get_interval in seconds.

        Args:
            reqs_per_sec_arg: number of requests per second specified
                for the throttle

        """
        ################################################################
        # create a sync throttle_mode throttle
        ################################################################
        a_throttle1 = Throttle(
            reqs_per_sec=reqs_per_sec_arg,
            bucket_size=1,
            convert_to_async=False,
            name="test_name",
        )

        interval = 1 / reqs_per_sec_arg
        interval_ns = interval * SECS_2_NS
        assert interval == a_throttle1.get_interval_secs()
        assert interval_ns == a_throttle1.get_interval_ns()

    ####################################################################
    # test_get_completion_time_secs
    ####################################################################
    # See conftest for reqs_per_sec_arg parametrized arg
    @staticmethod
    def test_get_completion_time_secs(reqs_per_sec_arg: float) -> None:
        """Method to test get completion time in seconds.

        Args:
            reqs_per_sec_arg: number of requests per second specified
                for the throttle

        """
        ################################################################
        # create a sync throttle_mode throttle
        ################################################################
        a_throttle1 = Throttle(
            reqs_per_sec=reqs_per_sec_arg,
            bucket_size=1,
            convert_to_async=False,
            name="test_name",
        )

        interval = 1 / reqs_per_sec_arg
        for num_reqs in range(1, 10):
            exp_completion_time = (num_reqs - 1) * interval
            exp_completion_time_ns = (num_reqs - 1) * interval * SECS_2_NS
            actual_completion_time = a_throttle1.get_completion_time_secs(
                num_requests=num_reqs,
                from_start=True,
            )
            actual_completion_time_ns = a_throttle1.get_completion_time_ns(
                num_requests=num_reqs,
                from_start=True,
            )
            assert actual_completion_time == exp_completion_time
            assert actual_completion_time_ns == exp_completion_time_ns

        for num_reqs in range(1, 10):
            exp_completion_time = num_reqs * interval
            exp_completion_time_ns = num_reqs * interval * SECS_2_NS
            actual_completion_time = a_throttle1.get_completion_time_secs(
                num_requests=num_reqs,
                from_start=False,
            )
            actual_completion_time_ns = a_throttle1.get_completion_time_ns(
                num_requests=num_reqs,
                from_start=False,
            )
            assert actual_completion_time == exp_completion_time
            assert actual_completion_time_ns == exp_completion_time_ns

    ####################################################################
    # test_decorated_func_get_interval
    ####################################################################
    # See conftest for reqs_per_sec_arg parametrized arg
    @staticmethod
    def test_decorated_func_get_interval(reqs_per_sec_arg: float) -> None:
        """Method to test get_interval on decorated function.

        Args:
            reqs_per_sec_arg: number of requests per second specified
                for the throttle

        """

        @throttle(reqs_per_sec=reqs_per_sec_arg)
        def func_sync() -> None:
            pass

        interval = 1 / reqs_per_sec_arg
        interval_ns = interval * SECS_2_NS
        assert func_sync.throttle.get_interval_secs() == interval
        assert func_sync.throttle.get_interval_ns() == interval_ns

        @throttle(reqs_per_sec=reqs_per_sec_arg)
        async def func_async() -> None:
            pass

        assert func_async.throttle.get_interval_secs() == interval
        assert func_async.throttle.get_interval_ns() == interval_ns

    ####################################################################
    # test_decorated_func_get_completion_time
    ####################################################################
    # See conftest for reqs_per_sec_arg parametrized arg
    @staticmethod
    def test_decorated_func_get_completion_time(reqs_per_sec_arg: float) -> None:
        """Method to test get completion time on decorated function.

        Args:
            reqs_per_sec_arg: number of requests per second specified
                for the throttle

        """

        @throttle(reqs_per_sec=reqs_per_sec_arg)
        def func_sync() -> None:
            pass

        interval = 1 / reqs_per_sec_arg
        for num_reqs in range(1, 10):
            exp_completion_time = (num_reqs - 1) * interval
            exp_completion_time_ns = (num_reqs - 1) * interval * SECS_2_NS
            actual_completion_time = func_sync.throttle.get_completion_time_secs(
                num_requests=num_reqs,
                from_start=True,
            )
            actual_completion_time_ns = func_sync.throttle.get_completion_time_ns(
                num_requests=num_reqs,
                from_start=True,
            )
            assert actual_completion_time == exp_completion_time
            assert actual_completion_time_ns == exp_completion_time_ns

        for num_reqs in range(1, 10):
            exp_completion_time = num_reqs * interval
            exp_completion_time_ns = num_reqs * interval * SECS_2_NS
            actual_completion_time = func_sync.throttle.get_completion_time_secs(
                num_requests=num_reqs,
                from_start=False,
            )
            actual_completion_time_ns = func_sync.throttle.get_completion_time_ns(
                num_requests=num_reqs,
                from_start=False,
            )
            assert actual_completion_time == exp_completion_time
            assert actual_completion_time_ns == exp_completion_time_ns

    ####################################################################
    # test_decorated_method_throttle_methods
    ####################################################################
    # See conftest for reqs_per_sec_arg parametrized arg
    @staticmethod
    def test_decorated_method_throttle_methods(reqs_per_sec_arg: float) -> None:
        """Method to test throttle methods on decorated class method.

        Args:
            reqs_per_sec_arg: number of requests per second specified
                for the throttle

        """

        class ExampleWorker:
            @throttle(reqs_per_sec=reqs_per_sec_arg)
            def work(self) -> None:
                pass

        worker = ExampleWorker()
        interval = 1 / reqs_per_sec_arg
        interval_ns = interval * SECS_2_NS

        assert worker.work.throttle.get_interval_secs() == interval
        assert worker.work.throttle.get_interval_ns() == interval_ns

        comp_secs_from_start = worker.work.throttle.get_completion_time_secs(
            num_requests=5,
            from_start=True,
        )
        assert comp_secs_from_start == 4 * interval

        comp_ns_from_start = worker.work.throttle.get_completion_time_ns(
            num_requests=5,
            from_start=True,
        )
        assert comp_ns_from_start == 4 * interval_ns

        comp_secs_not_start = worker.work.throttle.get_completion_time_secs(
            num_requests=5,
            from_start=False,
        )
        assert comp_secs_not_start == 5 * interval

        comp_ns_not_start = worker.work.throttle.get_completion_time_ns(
            num_requests=5,
            from_start=False,
        )
        assert comp_ns_not_start == 5 * interval_ns


SECS_2_NS: Final[int] = 1000000000
NS_2_SECS: Final[float] = 0.000000001


########################################################################
# RequestValidator class
########################################################################
class RequestValidator:  # ruff: ignore[too-many-public-methods]
    """Class to validate the requests."""

    ####################################################################
    # __init__
    ####################################################################
    def __init__(
        self,
        *,
        reqs_per_sec: float,
        throttle_mode: RunMode,
        bucket_size: float,
        total_num_requests: int,
        send_interval: float,
        send_intervals: list[float],
        path_interval_metrics: PathIntervalMetrics,
        t_throttle: Throttle = None,  # type: ignore[assignment]
        thread_count: ThreadCount = ThreadCount.ZERO,
        establish_intervals: bool = False,
    ) -> None:
        """Initialize the RequestValidator object.

        Args:
            reqs_per_sec: number of requests per second
            throttle_mode: specifies whether async or sync
            bucket_size: the leaky bucket threshold
            total_num_requests: specifies how many requests to make for the
                              test
            send_interval: the interval between sends
            send_intervals: the list of send intervals
            t_throttle: the throttle being used for this test
            thread_count: number of threads issuing requests
            establish_intervals: if True, the validate results needs to
                collect the intervals and store them for the remaining
                tests to use as baseline intervals
            path_interval_metrics: intervlas to use for zero delay paths

        """
        self.t_throttle = t_throttle
        self.reqs_per_sec = reqs_per_sec
        self.throttle_mode = throttle_mode
        self.thread_count = thread_count
        self.bucket_size = bucket_size
        self.send_interval = send_interval
        self.send_intervals = send_intervals
        self.establish_intervals = establish_intervals
        self.path_interval_metrics = path_interval_metrics

        # Single request item passed to exit. We need this
        # to be able to test an exit without args (i.e., request0)
        self.request_deque: deque[RequestItem] = deque()

        # list of request items from each thread
        self.request_items: list[RequestItem] = []

        self.idx = -1

        # calculate parms

        self.total_num_requests: int = total_num_requests

        self.target_interval = 1 / reqs_per_sec

        self.target_interval_ns = self.target_interval * SECS_2_NS

        self.total_expected_throttle_delay_ns: float = 0.0
        self.total_actual_throttle_delay_ns: float = 0.0

        self.create_mean_intervals: MeanIntervals = MeanIntervals()
        self.start_mean_intervals: MeanIntervals = MeanIntervals()
        self.throttle_arrival_mean_intervals: MeanIntervals = MeanIntervals()
        self.throttle_send_mean_intervals: MeanIntervals = MeanIntervals()
        self.target_arrival_mean_intervals: MeanIntervals = MeanIntervals()
        self.target_return_mean_intervals: MeanIntervals = MeanIntervals()

        self.request_mean_intervals: MeanIntervals = MeanIntervals()

        self.total_run_create_mean_intervals: MeanIntervals = MeanIntervals()
        self.total_run_start_mean_intervals: MeanIntervals = MeanIntervals()
        self.total_run_throttle_arrival_mean_intervals: MeanIntervals = MeanIntervals()
        self.total_run_throttle_send_mean_intervals: MeanIntervals = MeanIntervals()
        self.total_run_target_arrival_mean_intervals: MeanIntervals = MeanIntervals()
        self.total_run_target_return_mean_intervals: MeanIntervals = MeanIntervals()

        col_names = list(IntervalPath)

        path_intervals_index = pd.MultiIndex.from_product(
            iterables=[
                list(range(self.total_num_requests)),
                [IntervalCat.EXPECTED, IntervalCat.ACTUAL],
            ],
            names=["request_num", "interval_category"],
        )

        self.path_intervals = pd.DataFrame(
            data=np.zeros(
                shape=(math.prod(path_intervals_index.levshape), len(col_names))
            ),
            index=path_intervals_index,
            columns=col_names,
        )

        self.path_intervals_np = np.zeros(
            (self.total_num_requests, 2, len(col_names)), dtype=np.float64
        )

        self.path_intervals2: pd.DataFrame

        self.global_summary: pd.DataFrame

        self.idx = -1

    ################################################################
    # set_idx_and_times
    ################################################################
    def set_idx_and_times(self, request_item: RequestItem | None = None) -> RequestItem:
        # idx is initialized to -1, so following bump makes the first
        # request idx equal to zero
        self.idx += 1
        if request_item is None:
            request_item = self.request_deque.pop()
        request_item.target_arrival_times.actual_time_ns = perf_counter_ns()

        request_item.arrival_idx = self.idx  # first is zero

        request_item.throttle_arrival_times.actual_time_ns = (
            self.t_throttle._arrival_time_ns
        )

        request_item.throttle_next_target_time_ns = self.t_throttle._next_target_time_ns
        request_item.actual_throttle_delay_ns = self.t_throttle._wait_time_ns
        request_item.throttle_send_times.actual_time_ns = self.t_throttle.sent_time_ns
        self.request_items.append(request_item)

        def is_async_environment() -> bool:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                # Raised if there is no running event loop
                return False
            else:
                return True

        caller_frame = inspect.currentframe().f_back.f_back  # type: ignore [union-attr]
        assert caller_frame is not None
        if request_item.throttle_mode in {RunMode.SYNC, RunMode.SYNC_CONVERT}:
            assert is_async_environment() is False
            if request_item.throttle_mode == RunMode.SYNC_CONVERT:
                assert get_caller_info(caller_frame).func_name == "worker_thread_target"
            else:
                assert get_caller_info(caller_frame).func_name == "sync_send_request"
        else:
            assert is_async_environment() is True
            # we need to go back 1 frame for async_request
            if get_caller_info(caller_frame).func_name[0:13] == "async_request":
                caller_frame = caller_frame.f_back

            assert caller_frame is not None
            assert get_caller_info(caller_frame).func_name == "async_send_request"

        del caller_frame

        return request_item

    ####################################################################
    # validate_series
    ####################################################################
    def validate_series(self) -> None:  # ruff: ignore[too-many-locals, too-many-statements]
        """Validate the requests."""
        validate_start_time = perf_counter_ns()
        assert 0 < self.total_num_requests
        assert len(self.request_items) == self.total_num_requests

        # ensure that the request items are in order
        for idx, request_item in enumerate(self.request_items):
            assert idx == request_item.arrival_idx

        if not self.establish_intervals:
            self.path_interval_metrics.test_num += 1
        ################################################################
        # calculate the request intervals
        ################################################################
        self.process_request_items()

        ################################################################
        # print the request intervals
        ################################################################
        if not self.establish_intervals:
            max_diffs: MaxDiffs = self.display_request_intervals()
            assert 0 <= max_diffs.max_create_diff < Max_Diff_Threshold_SECS
            assert 0 <= max_diffs.max_start_diff < Max_Diff_Threshold_SECS
            assert 0 <= max_diffs.max_throttle_arrival_diff < Max_Diff_Threshold_SECS
            assert 0 <= max_diffs.max_throttle_send_diff < Max_Diff_Threshold_SECS
            assert 0 <= max_diffs.max_target_arrival_diff < Max_Diff_Threshold_SECS
            assert 0 <= max_diffs.max_target_return_diff < Max_Diff_Threshold_SECS

            assert (
                self.request_mean_intervals.interval_diff_ratio
                <= MAX_RATIO_EXP_VS_ACT_DELAY
            )

        self.idx = -1
        validate_end_time = perf_counter_ns()
        total_val_time = (validate_end_time - validate_start_time) * NS_2_SECS
        print(f"\n*** total validate time: {total_val_time}")

    ####################################################################
    # process_request_items
    ####################################################################
    def display_over_budget_items(
        self, expected_row_sums, actual_row_sums, df_impact
    ) -> None:

        # 4. Filter for Slow Tests (Actual exceeded Expected by > 10%)
        # Guard against dividing by zero if expected time is somehow 0
        percent_over_budget = (
            actual_row_sums - expected_row_sums
        ) / expected_row_sums.replace(0, 1)
        slow_test_ids = percent_over_budget[percent_over_budget > 0.10].index

        # 5. Print the Terminal-Friendly Bottleneck Report
        print("\n" + "=" * 70)
        print(" ⏱️  PYTEST PERFORMANCE BOTTLENECK REPORT ")
        print("=" * 70)

        if len(slow_test_ids) == 0:
            print(" ✅ SUCCESS: All tests stayed within 10% of their expected budgets!")
            print("=" * 70)
            return

        print(
            f" 🔥 ALERT: {len(slow_test_ids)} test(s) exceeded the 10% budget threshold.\n"
        )

        for test_id in slow_test_ids:
            over_pct = percent_over_budget.loc[test_id] * 100
            tot_act = actual_row_sums.loc[test_id]
            tot_exp = expected_row_sums.loc[test_id]

            print(f"👉 Test #{test_id} blew past budget by +{over_pct:.1f}%")
            print(f"   [Total Expected: {tot_exp:.4f}s | Total Actual: {tot_act:.4f}s]")
            print(f"   Breakdown of Impact (% of entire budget consumed by overhead):")

            # Pull out the impact row for this specific test
            test_impacts = df_impact.loc[test_id]

            # Sort intervals so the biggest bottleneck is always listed first!
            sorted_intervals = test_impacts.sort_values(ascending=False)

            for interval, impact_val in sorted_intervals.items():
                impact_pct = impact_val * 100
                # Visual indicator: flag intervals with a ⚠️ if they took > 2% of budget
                flag = "⚠️ " if impact_pct > 2.0 else "  "
                print(f"     {flag}{interval}: +{impact_pct:.1f}% impact")
            print("-" * 50)

        print("=" * 70)

    ####################################################################
    # process_request_items
    ####################################################################
    def process_request_items(self) -> None:
        """Validate the results for sync leaky bucket."""
        # Calculate the expected times and intervals for each of the
        # expected and actual times.

        # set the start_times values for the first request

        # set the throttle_arrival_times values for the first request
        # set the throttle_send_times values for the first request
        # set the target_arrival_times values for the first request
        # set the target_return_times values for the first request

        amount_in_bucket_ns = 0.0  # self.target_interval_ns  # init with 1st
        max_bucket_amount_ns = self.bucket_size * self.target_interval_ns

        for idx, request_item in enumerate(self.request_items):
            expected_values: list[float] = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
            actual_values: list[float] = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
            ############################################################
            # Create
            ############################################################
            prev_request_item = self.get_same_thread_prev_request_item(request_item)
            if prev_request_item:  # if previous item was found
                request_item.create_times.set_values(
                    expected_interval_ns=self.path_interval_metrics.expected_path_overhead[
                        self.thread_count.value,
                        self.throttle_mode.value,
                        IntervalPath.CREATE.value,
                    ],
                    other_item=prev_request_item.target_return_times,
                )
                actual_values[IntervalPath.CREATE.value] = (
                    request_item.create_times.actual_time_ns
                    - prev_request_item.target_return_times.actual_time_ns
                )

            else:
                request_item.create_times.set_values(
                    expected_interval_ns=0.0, other_item=request_item.create_times
                )
                # we want zeros for the first request, so set value to
                # the negative of the overhead and it will zero out when
                # added below to the entire row of overhead values
                expected_values[IntervalPath.CREATE.value] = -(
                    self.path_interval_metrics.expected_path_overhead[
                        self.thread_count.value,
                        self.throttle_mode.value,
                        IntervalPath.CREATE.value,
                    ]
                )

            ############################################################
            # Start
            ############################################################
            request_item.start_times.set_values(
                expected_interval_ns=request_item.pause_delay_ns
                + self.path_interval_metrics.expected_path_overhead[
                    self.thread_count.value,
                    self.throttle_mode.value,
                    IntervalPath.START.value,
                ],
                other_item=request_item.create_times,
            )
            expected_values[IntervalPath.START.value] = request_item.pause_delay_ns
            actual_values[IntervalPath.START.value] = (
                request_item.start_times.actual_time_ns
                - request_item.create_times.actual_time_ns
            )

            ############################################################
            # Throttle Arrival
            ############################################################
            if idx > 0:
                request_item.lock_delay_ns = max(
                    0,
                    self.request_items[idx - 1].target_return_times.actual_time_ns
                    - request_item.start_times.actual_time_ns,
                )
                expected_values[IntervalPath.THROTTLE_ARRIVAL.value] = (
                    request_item.lock_delay_ns
                )
            request_item.throttle_arrival_times.set_values(
                expected_interval_ns=request_item.lock_delay_ns
                + self.path_interval_metrics.expected_path_overhead[
                    self.thread_count.value,
                    self.throttle_mode.value,
                    IntervalPath.THROTTLE_ARRIVAL.value,
                ],
                other_item=request_item.start_times,
            )
            actual_values[IntervalPath.THROTTLE_ARRIVAL.value] = (
                request_item.throttle_arrival_times.actual_time_ns
                - request_item.start_times.actual_time_ns
            )

            ############################################################
            # Throttle Send
            ############################################################
            if idx > 0:
                interval_ns = self.request_items[
                    idx
                ].throttle_arrival_times.actual_time_ns - (
                    self.request_items[idx - 1].throttle_arrival_times.actual_time_ns
                )
            else:
                interval_ns = 0.0

            amount_in_bucket_ns = max(0, amount_in_bucket_ns - interval_ns)

            if max_bucket_amount_ns - amount_in_bucket_ns < self.target_interval_ns:
                request_item.expected_throttle_delay_ns = amount_in_bucket_ns - (
                    max_bucket_amount_ns - self.target_interval_ns
                )

                # We are calculating the interval from throttle arrival
                # to throttle arrival. But, the actual interval should
                # be from the time of send, after the throttle delay
                # has been done. Note that we add the target interval to
                # the bucket which will actually exceed the max amount.
                # The idea is that after the conceptual throttle delay,
                # the bucket will leak just enough to be full. So, the
                # end result is that the bucket is accurately accounted
                # for using the throttle to throttle delay.
                amount_in_bucket_ns += self.target_interval_ns
            else:  # there is room in the bucket
                request_item.expected_throttle_delay_ns = 0
                amount_in_bucket_ns += self.target_interval_ns

            request_item.expected_request_interval_ns = (
                request_item.start_times.expected_interval_ns
                + request_item.expected_throttle_delay_ns
                + request_item.target_delay_time_ns
            )

            request_item.throttle_send_times.set_values(
                expected_interval_ns=request_item.expected_throttle_delay_ns
                + self.path_interval_metrics.expected_path_overhead[
                    self.thread_count.value,
                    self.throttle_mode.value,
                    IntervalPath.THROTTLE_SEND.value,
                ],
                other_item=request_item.throttle_arrival_times,
            )
            expected_values[IntervalPath.THROTTLE_SEND.value] = (
                request_item.expected_throttle_delay_ns
            )
            actual_values[IntervalPath.THROTTLE_SEND.value] = (
                request_item.throttle_send_times.actual_time_ns
                - request_item.throttle_arrival_times.actual_time_ns
            )

            ############################################################
            # Target Arrival
            ############################################################
            request_item.target_arrival_times.set_values(
                expected_interval_ns=self.path_interval_metrics.expected_path_overhead[
                    self.thread_count.value,
                    self.throttle_mode.value,
                    IntervalPath.TARGET_ARRIVAL.value,
                ],
                other_item=request_item.throttle_send_times,
            )
            actual_values[IntervalPath.TARGET_ARRIVAL.value] = (
                request_item.target_arrival_times.actual_time_ns
                - request_item.throttle_send_times.actual_time_ns
            )

            ############################################################
            # Target Return
            ############################################################
            request_item.target_return_times.set_values(
                expected_interval_ns=request_item.target_delay_time_ns
                + self.path_interval_metrics.expected_path_overhead[
                    self.thread_count.value,
                    self.throttle_mode.value,
                    IntervalPath.TARGET_RETURN.value,
                ],
                other_item=request_item.target_arrival_times,
            )
            expected_values[IntervalPath.TARGET_RETURN.value] = (
                request_item.target_delay_time_ns
            )
            actual_values[IntervalPath.TARGET_RETURN.value] = (
                request_item.target_return_times.actual_time_ns
                - request_item.target_arrival_times.actual_time_ns
            )

            zero_path_values = self.path_interval_metrics.expected_path_overhead[
                self.thread_count.value, self.throttle_mode.value
            ]

            summed_values = expected_values + zero_path_values
            # print(f"\n*** {type(summed_values)=}, {summed_values=}")

            self.path_intervals.loc[
                (request_item.arrival_idx, IntervalCat.EXPECTED)
            ] = summed_values

            self.path_intervals.loc[(request_item.arrival_idx, IntervalCat.ACTUAL)] = (
                actual_values
            )

            ############################################################
            # place expected and actual rows into np array
            ############################################################
            self.path_intervals_np[
                request_item.arrival_idx, IntervalCat.EXPECTED.value
            ] = summed_values
            self.path_intervals_np[
                request_item.arrival_idx, IntervalCat.ACTUAL.value
            ] = actual_values

            tolerance_ratio = 0.02
            assert (
                abs(
                    request_item.actual_throttle_delay_ns
                    - request_item.expected_throttle_delay_ns
                )
                / self.target_interval_ns
                < tolerance_ratio
            )

        self.total_expected_throttle_delay_ns = sum(
            request_item.expected_throttle_delay_ns
            for request_item in self.request_items
        )

        self.total_actual_throttle_delay_ns = sum(
            request_item.actual_throttle_delay_ns for request_item in self.request_items
        )

        ################################################################
        # build dataframe from np array
        ################################################################
        col_names = list(IntervalPath)

        path_intervals_index = pd.MultiIndex.from_product(
            iterables=[
                list(range(self.total_num_requests)),
                [IntervalCat.EXPECTED, IntervalCat.ACTUAL],
            ],
            names=["request_num", "interval_category"],
        )

        self.path_intervals2 = pd.DataFrame(
            self.path_intervals_np.reshape(-1, 6),
            index=path_intervals_index,
            columns=col_names,
        )

        # 1. Scale the entire DataFrame up front
        df_scaled = self.path_intervals2 * NS_2_SECS

        # 2. Extract ALL Actual and Expected rows simultaneously using cross-sections
        # We drop the level so the indexes match exactly for vector math
        df_actual = df_scaled.xs(IntervalCat.ACTUAL, level=1)

        df_expected = df_scaled.xs(IntervalCat.EXPECTED, level=1)

        # 3. Perform vectorized math across the entire DataFrame instantly
        df_diff = df_actual - df_expected
        print(f"\n*** df_diff:\n {df_diff}")
        df_ratio = df_actual.div(df_expected).replace([np.inf, -np.inf], np.nan)

        # 1. Calculate the sum of the expected values for each row
        expected_row_sums = df_expected.sum(axis=1)
        total_expected_sum = sum(expected_row_sums)

        formatted_summary = expected_row_sums.map(
            lambda x: f"{x:16.12f}" if not pd.isna(x) else f"{'NaN':>16}"
        )
        print(f"\n*** expected_row_sums:\n {formatted_summary}")

        print(f"\n*** {total_expected_sum=}")

        actual_row_sums = df_actual.sum(axis=1)

        formatted_summary = actual_row_sums.map(
            lambda x: f"{x:16.12f}" if not pd.isna(x) else f"{'NaN':>16}"
        )
        print(f"\n*** actual_row_sums:\n {formatted_summary}")

        # 2. Divide df_diff by the row sums across the matching rows (axis=0)
        df_impact = df_diff.div(expected_row_sums, axis=0).replace(
            [np.inf, -np.inf], np.nan
        )

        self.display_over_budget_items(expected_row_sums, actual_row_sums, df_impact)

        # print(f"\n*** df_impact:\n {df_impact}")

        # 4. Combine everything back into a single multi-indexed DataFrame
        # This builds a 4-row block for EVERY request_num simultaneously
        self.global_summary = (
            pd.concat(
                {
                    "ACTUAL": df_actual,
                    "EXPECTED": df_expected,
                    "DIFFERENCE": df_diff,
                    "RATIO": df_ratio,
                    "IMPACT": df_impact,
                },
                names=["SUMMARY_TYPE"],
            )
            .reorder_levels(["request_num", "SUMMARY_TYPE"])
            .sort_index()
        )

        formatted_summary = self.global_summary.map(
            lambda x: f"{x:16.12f}" if not pd.isna(x) else f"{'NaN':>16}"
        )

        # 6. Group by request_num and print each section cleanly
        for req_num, group in formatted_summary.groupby(level="request_num"):
            print(f"\n=== Request Num: {req_num} ===")
            # Dropping the request_num index level makes the printout look like a clean table
            print(group.droplevel("request_num"))

        summary_intervals_group = self.global_summary.groupby("SUMMARY_TYPE")

        summary_intervals = summary_intervals_group.sum()

        print(f"\n*** summary intervals group:\n {summary_intervals}")

        mean_intervals = summary_intervals_group.mean()

        print(f"\n*** mean intervals group:\n {mean_intervals}")

        print(f"\n*** type summary intervals group:\n {type(summary_intervals)}")
        print(f"\n*** index summary intervals group:\n {summary_intervals.index}")

        df_actual2 = summary_intervals.loc["ACTUAL"]
        print(f"\n*** df_actual2:\n {df_actual2}")

        df_expected2 = summary_intervals.loc["EXPECTED"]
        print(f"\n*** df_expected2:\n {df_expected2}")
        #
        # # 3. Perform vectorized math across the entire DataFrame instantly
        df_diff2 = df_actual2 - df_expected2
        print(f"\n*** df_diff2:\n {df_diff2}")
        df_ratio2 = df_actual2.div(df_expected2).replace([np.inf, -np.inf], np.nan)
        print(f"\n*** df_ratio2:\n {df_ratio2}")

        # unstacked = self.global_summary.unstack(level="SUMMARY_TYPE")
        # total_actual = unstacked["ACTUAL"].sum(axis=1)
        # total_expected = unstacked["EXPECTED"].sum(axis=1)
        #
        # slow_test_ids = total_expected[total_actual > (total_expected * 1.10)].index
        #
        # print(f"Tests that blew past the 10% threshold: {list(slow_test_ids)}\n")
        #
        # # 2. For those slow tests, isolate the 'impact_pct' row to see the true offenders
        # # We slice the MultiIndex to show only our slow tests and the impact category
        # culprit_matrix = self.global_summary.loc[(slow_test_ids, "IMPACT"), :]
        #
        # print(
        #     "--- Impact Percentages (Percentage of Total Budget Blown by Interval) ---"
        # )
        # print(culprit_matrix.round(4) * 100)  # Convert to clean percentages

        # # Extract unstacked versions to easily do math across rows
        # # This transforms 'Category' from rows into columns temporarily
        # df_unstacked = df_scaled.unstack(level="interval_category")
        #
        # print(f"\n*** df_unstacked:\n {df_unstacked}")
        #
        # # Calculate differences for all intervals
        # df_diff = df_unstacked[IntervalCat.ACTUAL] - df_unstacked[IntervalCat.EXPECTED]
        #
        # # Calculate total expected budget per test (Sum of all 6
        # # intervals)
        # total_expected = df_unstacked[IntervalCat.EXPECTED].sum(axis=1)
        #
        # # Calculate IMPACT: (Interval Difference / Total Test Budget)
        # # This tells you exactly what % of the overall budget this
        # # specific interval blew.
        # df_impact = df_diff.div(total_expected, axis=0)
        #
        # # Rebuild the MultiIndex DataFrame with our new calculated
        # # categories. Put categories back into the index rows
        # df_diff.columns = pd.MultiIndex.from_product([["difference"], df_diff.columns])
        # df_impact.columns = pd.MultiIndex.from_product(
        #     [["impact_pct"], df_impact.columns]
        # )
        #
        # # Combine everything back together into a clean master DataFrame
        # df_final = pd.concat(
        #     [
        #         df_scaled,
        #         df_diff.stack(future_stack=True),
        #         df_impact.stack(future_stack=True),
        #     ]
        # ).sort_index()
        #
        # print(f"\n*** df_final:\n {df_final}")

        ################################################################
        # create
        ################################################################
        self.create_mean_intervals.sum_expected_interval_ns = sum(
            request_item.create_times.expected_interval_ns
            for request_item in self.request_items
        )
        self.create_mean_intervals.sum_actual_interval_ns = sum(
            request_item.create_times.actual_interval_ns
            for request_item in self.request_items
        )
        self.create_mean_intervals.set_values(num_values=self.total_num_requests)

        self.save_results(stats=self.create_mean_intervals, path=IntervalPath.CREATE)

        self.request_mean_intervals.sum_expected_interval_ns += (
            self.create_mean_intervals.sum_expected_interval_ns
        )
        self.request_mean_intervals.sum_actual_interval_ns += (
            self.create_mean_intervals.sum_actual_interval_ns
        )

        ################################################################
        # start
        ################################################################
        self.start_mean_intervals.sum_expected_interval_ns = sum(
            request_item.start_times.expected_interval_ns
            for request_item in self.request_items
        )
        self.start_mean_intervals.sum_actual_interval_ns = sum(
            request_item.start_times.actual_interval_ns
            for request_item in self.request_items
        )
        self.start_mean_intervals.set_values(num_values=self.total_num_requests)

        self.save_results(stats=self.start_mean_intervals, path=IntervalPath.START)

        self.request_mean_intervals.sum_expected_interval_ns += (
            self.start_mean_intervals.sum_expected_interval_ns
        )
        self.request_mean_intervals.sum_actual_interval_ns += (
            self.start_mean_intervals.sum_actual_interval_ns
        )

        ################################################################
        # throttle arrival
        ################################################################
        self.throttle_arrival_mean_intervals.sum_expected_interval_ns = sum(
            request_item.throttle_arrival_times.expected_interval_ns
            for request_item in self.request_items
        )
        self.throttle_arrival_mean_intervals.sum_actual_interval_ns = sum(
            request_item.throttle_arrival_times.actual_interval_ns
            for request_item in self.request_items
        )
        self.throttle_arrival_mean_intervals.set_values(
            num_values=self.total_num_requests
        )

        self.save_results(
            stats=self.throttle_arrival_mean_intervals,
            path=IntervalPath.THROTTLE_ARRIVAL,
        )

        self.request_mean_intervals.sum_expected_interval_ns += (
            self.throttle_arrival_mean_intervals.sum_expected_interval_ns
        )
        self.request_mean_intervals.sum_actual_interval_ns += (
            self.throttle_arrival_mean_intervals.sum_actual_interval_ns
        )

        ################################################################
        # throttle send
        ################################################################
        self.throttle_send_mean_intervals.sum_expected_interval_ns = sum(
            request_item.throttle_send_times.expected_interval_ns
            for request_item in self.request_items
        )
        self.throttle_send_mean_intervals.sum_actual_interval_ns = sum(
            request_item.throttle_send_times.actual_interval_ns
            for request_item in self.request_items
        )
        self.throttle_send_mean_intervals.set_values(num_values=self.total_num_requests)

        self.save_results(
            stats=self.throttle_send_mean_intervals,
            path=IntervalPath.THROTTLE_SEND,
        )

        self.request_mean_intervals.sum_expected_interval_ns += (
            self.throttle_send_mean_intervals.sum_expected_interval_ns
        )
        self.request_mean_intervals.sum_actual_interval_ns += (
            self.throttle_send_mean_intervals.sum_actual_interval_ns
        )

        ################################################################
        # target arrival
        ################################################################
        self.target_arrival_mean_intervals.sum_expected_interval_ns = sum(
            request_item.target_arrival_times.expected_interval_ns
            for request_item in self.request_items
        )
        self.target_arrival_mean_intervals.sum_actual_interval_ns = sum(
            request_item.target_arrival_times.actual_interval_ns
            for request_item in self.request_items
        )
        self.target_arrival_mean_intervals.set_values(
            num_values=self.total_num_requests
        )

        self.save_results(
            stats=self.target_arrival_mean_intervals,
            path=IntervalPath.TARGET_ARRIVAL,
        )

        self.request_mean_intervals.sum_expected_interval_ns += (
            self.target_arrival_mean_intervals.sum_expected_interval_ns
        )
        self.request_mean_intervals.sum_actual_interval_ns += (
            self.target_arrival_mean_intervals.sum_actual_interval_ns
        )

        ################################################################
        # target return
        ################################################################
        self.target_return_mean_intervals.sum_expected_interval_ns = sum(
            request_item.target_return_times.expected_interval_ns
            for request_item in self.request_items
        )
        self.target_return_mean_intervals.sum_actual_interval_ns = sum(
            request_item.target_return_times.actual_interval_ns
            for request_item in self.request_items
        )
        self.target_return_mean_intervals.set_values(num_values=self.total_num_requests)

        self.save_results(
            stats=self.target_return_mean_intervals,
            path=IntervalPath.TARGET_RETURN,
        )

        self.request_mean_intervals.sum_expected_interval_ns += (
            self.target_return_mean_intervals.sum_expected_interval_ns
        )
        self.request_mean_intervals.sum_actual_interval_ns += (
            self.target_return_mean_intervals.sum_actual_interval_ns
        )

        self.request_mean_intervals.set_values(num_values=self.total_num_requests)

        if self.establish_intervals:
            self.load_mean_intervals()
        else:
            self.process_total_run_mean_intervals()

    ####################################################################
    # get_same_thread_prev_request_item
    ####################################################################
    def process_performance_data(results_accumulator) -> DataFrame:
        # 1. Build the base DataFrame (Only contains 'actual' and 'expected')
        df = (
            pd.DataFrame(results_accumulator)
            .set_index(["Test_Number", "Category"])
            .sort_index()
        )

        # 2. Extract unstacked versions to easily do math across rows
        # This transforms 'Category' from rows into columns temporarily
        df_unstacked = df.unstack(level="Category")

        # 3. Calculate absolute differences for all intervals
        df_diff = df_unstacked["actual"] - df_unstacked["expected"]

        # 4. Calculate total expected budget per test (Sum of all 6 intervals)
        total_expected = df_unstacked["expected"].sum(axis=1)

        # 5. Calculate IMPACT: (Interval Difference / Total Test Budget)
        # This tells you exactly what % of the overall budget this specific interval blew.
        df_impact = df_diff.div(total_expected, axis=0)

        # 6. Rebuild the MultiIndex DataFrame with our new calculated categories
        # Put categories back into the index rows
        df_diff.columns = pd.MultiIndex.from_product([["difference"], df_diff.columns])
        df_impact.columns = pd.MultiIndex.from_product(
            [["impact_pct"], df_impact.columns]
        )

        # Combine everything back together into a clean master DataFrame
        df_final = pd.concat(
            [df, df_diff.stack(future_stack=True), df_impact.stack(future_stack=True)]
        ).sort_index()

        return df_final

    ####################################################################
    # get_same_thread_prev_request_item
    ####################################################################
    def get_same_thread_prev_request_item(
        self, request_item: RequestItem
    ) -> RequestItem | None:
        """Get previous request item in same thread.

        Args:
            request_item: the request item whose previous request item
                is to be obtained

        Returns:
              Request_item if a previous item is found, otherwise None
        """
        for idx in range(request_item.arrival_idx - 1, -1, -1):
            if self.request_items[idx].thread_idx == request_item.thread_idx:
                return self.request_items[idx]

        return None

    ####################################################################
    # get_same_thread_next_request_item
    ###################################################################
    def get_same_thread_next_request_item(
        self, request_item: RequestItem
    ) -> RequestItem | None:
        """Get next request item in same thread.

        Args:
            request_item: the request item whose next request item is to
                be obtained

        Returns:
              Request_item if a next item is found, otherwise None

        """
        for idx in range(request_item.arrival_idx + 1, len(self.request_items)):
            if self.request_items[idx].thread_idx == request_item.thread_idx:
                return self.request_items[idx]

        return None

    ####################################################################
    # display_request_intervals
    ###################################################################
    def display_request_intervals(self) -> MaxDiffs:  # ruff: ignore[too-many-branches, too-many-locals, too-many-statements]
        """Built line by line display of each request times.

        Returns:
            MaxDiffs containing the max differences in expected vs
                actual intervals

        """
        flowers(
            f"Request Interval Times for Request: {self.path_interval_metrics.test_num}"
        )

        max_diffs = MaxDiffs()
        for idx, request_item in enumerate(self.request_items):
            print("\n")

            # build line 0
            print(
                f"\n  idx, thread: {request_item.arrival_idx:2}, "
                f"{request_item.thread_idx:2} "
                "|           create "
                "|            start "
                "| throttle_arrival "
                "|    throttle_send "
                "|   target_arrival "
                "|    target_return |"
            )

            # build line 1
            print(
                f"            expected: "
                f"| {request_item.create_times.expected_interval_sec:16.6f} "
                f"| {request_item.start_times.expected_interval_sec:16.6f} "
                f"| {request_item.throttle_arrival_times.expected_interval_sec:16.6f} "
                f"| {request_item.throttle_send_times.expected_interval_sec:16.6f} "
                f"| {request_item.target_arrival_times.expected_interval_sec:16.6f} "
                f"| {request_item.target_return_times.expected_interval_sec:16.6f} |"
            )
            print(
                f"         df expected: "
                f"| {self.path_intervals.loc[(request_item.arrival_idx, IntervalCat.EXPECTED), IntervalPath.CREATE] * NS_2_SECS:16.6f} "
                f"| {self.path_intervals.loc[(request_item.arrival_idx, IntervalCat.EXPECTED), IntervalPath.START] * NS_2_SECS:16.6f} "
                f"| {self.path_intervals.loc[(request_item.arrival_idx, IntervalCat.EXPECTED), IntervalPath.THROTTLE_ARRIVAL] * NS_2_SECS:16.6f} "
                f"| {self.path_intervals.loc[(request_item.arrival_idx, IntervalCat.EXPECTED), IntervalPath.THROTTLE_SEND] * NS_2_SECS:16.6f} "
                f"| {self.path_intervals.loc[(request_item.arrival_idx, IntervalCat.EXPECTED), IntervalPath.TARGET_ARRIVAL] * NS_2_SECS:16.6f} "
                f"| {self.path_intervals.loc[(request_item.arrival_idx, IntervalCat.EXPECTED), IntervalPath.TARGET_RETURN] * NS_2_SECS:16.6f} |"
            )

            # build line 2

            print(
                f"              actual: "
                f"| {request_item.create_times.actual_interval_sec:16.6f} "
                f"| {request_item.start_times.actual_interval_sec:16.6f} "
                f"| {request_item.throttle_arrival_times.actual_interval_sec:16.6f} "
                f"| {request_item.throttle_send_times.actual_interval_sec:16.6f} "
                f"| {request_item.target_arrival_times.actual_interval_sec:16.6f} "
                f"| {request_item.target_return_times.actual_interval_sec:16.6f} |"
            )
            print(
                f"           df actual: "
                f"| {self.path_intervals.loc[(request_item.arrival_idx, IntervalCat.ACTUAL), IntervalPath.CREATE] * NS_2_SECS:16.6f} "
                f"| {self.path_intervals.loc[(request_item.arrival_idx, IntervalCat.ACTUAL), IntervalPath.START] * NS_2_SECS:16.6f} "
                f"| {self.path_intervals.loc[(request_item.arrival_idx, IntervalCat.ACTUAL), IntervalPath.THROTTLE_ARRIVAL] * NS_2_SECS:16.6f} "
                f"| {self.path_intervals.loc[(request_item.arrival_idx, IntervalCat.ACTUAL), IntervalPath.THROTTLE_SEND] * NS_2_SECS:16.6f} "
                f"| {self.path_intervals.loc[(request_item.arrival_idx, IntervalCat.ACTUAL), IntervalPath.TARGET_ARRIVAL] * NS_2_SECS:16.6f} "
                f"| {self.path_intervals.loc[(request_item.arrival_idx, IntervalCat.ACTUAL), IntervalPath.TARGET_RETURN] * NS_2_SECS:16.6f} |"
            )

            # build line 3

            print(
                f"          difference: "
                f"| {request_item.create_times.interval_diff_sec:16.6f} "
                f"| {request_item.start_times.interval_diff_sec:16.6f} "
                f"| {request_item.throttle_arrival_times.interval_diff_sec:16.6f} "
                f"| {request_item.throttle_send_times.interval_diff_sec:16.6f} "
                f"| {request_item.target_arrival_times.interval_diff_sec:16.6f} "
                f"| {request_item.target_return_times.interval_diff_sec:16.6f} |"
            )

            # build line 4

            print(
                f"               ratio: "
                f"| {request_item.create_times.interval_diff_ratio:16.6f} "
                f"| {request_item.start_times.interval_diff_sec:16.6f} "
                f"| {request_item.throttle_arrival_times.interval_diff_ratio:16.6f} "
                f"| {request_item.throttle_send_times.interval_diff_ratio:16.6f} "
                f"| {request_item.target_arrival_times.interval_diff_ratio:16.6f} "
                f"| {request_item.target_return_times.interval_diff_ratio:16.6f} |"
            )

            # print("\n path intervals dataframe")
            # formatted_row = (
            #     self.path_intervals.loc[request_item.arrival_idx] * NS_2_SECS
            # ).map("{:16.6f}".format)
            # print(formatted_row)
            # print(
            #     f"{self.path_intervals.loc[request_item.arrival_idx] * NS_2_SECS:16.6f}"
            # )

            # 1. Isolate the two categories for this specific request
            # number
            row_actual = (
                self.path_intervals.loc[(request_item.arrival_idx, IntervalCat.ACTUAL)]
                * NS_2_SECS
            )
            row_expected = (
                self.path_intervals.loc[
                    (request_item.arrival_idx, IntervalCat.EXPECTED)
                ]
                * NS_2_SECS
            )

            # 2. Compute difference and ratio
            row_diff = row_actual - row_expected
            row_ratio = np.where(row_expected != 0, row_actual / row_expected, np.nan)

            # 3. Combine into a temporary DataFrame with custom row
            # indices
            summary_df = pd.DataFrame(
                [row_actual, row_expected, row_diff, row_ratio],
                index=["ACTUAL", "EXPECTED", "DIFFERENCE", "RATIO"],
            )

            # 4. Format every element in the DataFrame to respect your
            # 16.6f width
            # This safely handles NaNs in the ratio row by substituting
            # spaces
            formatted_df = summary_df.map(
                lambda x: f"{x:16.6f}" if not pd.isna(x) else f"{'NaN':>16}"
            )

            # 5. Print the final clean table
            print(formatted_df)

            ############################################################
            # set MaxDiffs
            ############################################################
            max_diffs.max_create_diff = self.get_max_deviation_from_zero(
                max_diffs.max_create_diff, request_item.create_times.interval_diff_sec
            )
            max_diffs.max_start_diff = self.get_max_deviation_from_zero(
                max_diffs.max_start_diff, request_item.start_times.interval_diff_sec
            )
            max_diffs.max_throttle_arrival_diff = self.get_max_deviation_from_zero(
                max_diffs.max_throttle_arrival_diff,
                request_item.throttle_arrival_times.interval_diff_sec,
            )
            max_diffs.max_throttle_send_diff = self.get_max_deviation_from_zero(
                max_diffs.max_throttle_send_diff,
                request_item.throttle_send_times.interval_diff_sec,
            )
            max_diffs.max_target_arrival_diff = self.get_max_deviation_from_zero(
                max_diffs.max_target_arrival_diff,
                request_item.target_arrival_times.interval_diff_sec,
            )
            max_diffs.max_target_return_diff = self.get_max_deviation_from_zero(
                max_diffs.max_target_return_diff,
                request_item.target_return_times.interval_diff_sec,
            )

        # 5. Format the entire multi-indexed DataFrame in one shot
        formatted_summary = self.global_summary.map(
            lambda x: f"{x:16.9f}" if not pd.isna(x) else f"{'NaN':>16}"
        )

        # 6. Group by request_num and print each section cleanly
        for req_num, group in formatted_summary.groupby(level="request_num"):
            print(
                f"\n=== Request Num | Thread: {req_num} | {self.request_items[req_num].thread_idx}  ==="
            )
            # Dropping the request_num index level makes the printout look like a clean table
            print(group.droplevel("request_num"))

        ################################################################
        # print mean intervals
        ################################################################
        flowers("Mean Intervals Summary:")
        # build line 0
        print(
            "\n         mean values: "
            "|           create "
            "|            start "
            "| throttle_arrival "
            "|    throttle_send "
            "|   target_arrival "
            "|    target_return |"
        )

        # build line 1
        print(
            f"            expected: "
            f"| {self.create_mean_intervals.mean_expected_interval_sec:16.9f} "
            f"| {self.start_mean_intervals.mean_expected_interval_sec:16.9f} "
            f"| {self.throttle_arrival_mean_intervals.mean_expected_interval_sec:16.9f} "
            f"| {self.throttle_send_mean_intervals.mean_expected_interval_sec:16.9f} "
            f"| {self.target_arrival_mean_intervals.mean_expected_interval_sec:16.9f} "
            f"| {self.target_return_mean_intervals.mean_expected_interval_sec:16.9f} |"
        )

        # build line 2

        print(
            f"              actual: "
            f"| {self.create_mean_intervals.mean_actual_interval_sec:16.9f} "
            f"| {self.start_mean_intervals.mean_actual_interval_sec:16.9f} "
            f"| {self.throttle_arrival_mean_intervals.mean_actual_interval_sec:16.9f} "
            f"| {self.throttle_send_mean_intervals.mean_actual_interval_sec:16.9f} "
            f"| {self.target_arrival_mean_intervals.mean_actual_interval_sec:16.9f} "
            f"| {self.target_return_mean_intervals.mean_actual_interval_sec:16.9f} |"
        )

        # build line 3

        print(
            f"          difference: "
            f"| {self.create_mean_intervals.interval_diff_sec:16.9f} "
            f"| {self.start_mean_intervals.interval_diff_sec:16.9f} "
            f"| {self.throttle_arrival_mean_intervals.interval_diff_sec:16.9f} "
            f"| {self.throttle_send_mean_intervals.interval_diff_sec:16.9f} "
            f"| {self.target_arrival_mean_intervals.interval_diff_sec:16.9f} "
            f"| {self.target_return_mean_intervals.interval_diff_sec:16.9f} |"
        )

        # build line 4

        print(
            f"               ratio: "
            f"| {self.create_mean_intervals.interval_diff_ratio:16.9f} "
            f"| {self.start_mean_intervals.interval_diff_ratio:16.9f} "
            f"| {self.throttle_arrival_mean_intervals.interval_diff_ratio:16.9f} "
            f"| {self.throttle_send_mean_intervals.interval_diff_ratio:16.9f} "
            f"| {self.target_arrival_mean_intervals.interval_diff_ratio:16.9f} "
            f"| {self.target_return_mean_intervals.interval_diff_ratio:16.9f} |"
        )

        sum_mean_expected_intervals = (
            self.create_mean_intervals.mean_expected_interval_sec
            + self.start_mean_intervals.mean_expected_interval_sec
            + self.throttle_arrival_mean_intervals.mean_expected_interval_sec
            + self.throttle_send_mean_intervals.mean_expected_interval_sec
            + self.target_arrival_mean_intervals.mean_expected_interval_sec
            + self.target_return_mean_intervals.mean_expected_interval_sec
        )

        sum_mean_actual_intervals = (
            self.create_mean_intervals.mean_actual_interval_sec
            + self.start_mean_intervals.mean_actual_interval_sec
            + self.throttle_arrival_mean_intervals.mean_actual_interval_sec
            + self.throttle_send_mean_intervals.mean_actual_interval_sec
            + self.target_arrival_mean_intervals.mean_actual_interval_sec
            + self.target_return_mean_intervals.mean_actual_interval_sec
        )
        print(f"\n{sum_mean_expected_intervals=:2.9f}")
        print(f"   {sum_mean_actual_intervals=:2.9f}")

        if sum_mean_expected_intervals != 0:
            print(f"\n{sum_mean_actual_intervals / sum_mean_expected_intervals=:16.9f}")

        ################################################################
        # print all requests values
        ################################################################
        flowers("All Requests Summary:")
        all_request_expected_secs = (
            self.request_mean_intervals.sum_expected_interval_ns * NS_2_SECS
        )
        all_request_actual_secs = (
            self.request_mean_intervals.sum_actual_interval_ns * NS_2_SECS
        )
        all_request_diff_secs = self.request_mean_intervals.interval_diff_sec
        all_request_diff_pct = self.request_mean_intervals.interval_diff_ratio

        print("\n")
        print(f"{all_request_expected_secs=:11.9f}")
        print(f"{all_request_actual_secs=:11.9f}")
        print(f"{all_request_diff_secs=:11.9f}")
        print(f"{all_request_diff_pct=:11.9f}")

        flowers("Total Throttle Delay Summary:")
        total_exp_throttle_delay_sec = self.total_expected_throttle_delay_ns * NS_2_SECS
        total_act_throttle_delay_sec = self.total_actual_throttle_delay_ns * NS_2_SECS
        print(f"{total_exp_throttle_delay_sec=:0.9f}")
        print(f"{total_act_throttle_delay_sec=:0.9f}")

        self.display_summary_stats()

        return max_diffs

    ####################################################################
    # display_summary_stats
    ####################################################################
    def display_summary_stats(self) -> None:

        flowers("Total Run Intervals Summary:")
        # build line 0
        print(
            "\n         mean values: "
            "|           create "
            "|            start "
            "| throttle_arrival "
            "|    throttle_send "
            "|   target_arrival "
            "|    target_return |"
        )

        ################################################################
        # create
        ################################################################
        for test_num in range(1, self.path_interval_metrics.test_num + 1):
            # build line 0
            print(
                f"\n      {test_num=:4.0f} : "
                "|           create "
                "|            start "
                "| throttle_arrival "
                "|    throttle_send "
                "|   target_arrival "
                "|    target_return |"
            )

            create_val = (
                self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
                    test_num
                ][IntervalPath.CREATE][IntervalCat.EXPECTED]
                * NS_2_SECS
            )

            start_val = (
                self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
                    test_num
                ][IntervalPath.START][IntervalCat.EXPECTED]
                * NS_2_SECS
            )

            t_arr_val = (
                self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
                    test_num
                ][IntervalPath.THROTTLE_ARRIVAL][IntervalCat.EXPECTED]
                * NS_2_SECS
            )

            t_send_val = (
                self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
                    test_num
                ][IntervalPath.THROTTLE_SEND][IntervalCat.EXPECTED]
                * NS_2_SECS
            )

            targ_arr_val = (
                self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
                    test_num
                ][IntervalPath.TARGET_ARRIVAL][IntervalCat.EXPECTED]
                * NS_2_SECS
            )

            targ_ret_val = (
                self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
                    test_num
                ][IntervalPath.TARGET_RETURN][IntervalCat.EXPECTED]
                * NS_2_SECS
            )

            # build line 1
            print(
                f"            expected: "
                f"| {create_val:16.9f} "
                f"| {start_val:16.9f} "
                f"| {t_arr_val:16.9f} "
                f"| {t_send_val:16.9f} "
                f"| {targ_arr_val:16.9f} "
                f"| {targ_ret_val:16.9f} |"
            )

            # build line 2

            create_val = (
                self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
                    test_num
                ][IntervalPath.CREATE][IntervalCat.ACTUAL]
                * NS_2_SECS
            )

            start_val = (
                self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
                    test_num
                ][IntervalPath.START][IntervalCat.ACTUAL]
                * NS_2_SECS
            )

            t_arr_val = (
                self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
                    test_num
                ][IntervalPath.THROTTLE_ARRIVAL][IntervalCat.ACTUAL]
                * NS_2_SECS
            )

            t_send_val = (
                self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
                    test_num
                ][IntervalPath.THROTTLE_SEND][IntervalCat.ACTUAL]
                * NS_2_SECS
            )

            targ_arr_val = (
                self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
                    test_num
                ][IntervalPath.TARGET_ARRIVAL][IntervalCat.ACTUAL]
                * NS_2_SECS
            )

            targ_ret_val = (
                self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
                    test_num
                ][IntervalPath.TARGET_RETURN][IntervalCat.ACTUAL]
                * NS_2_SECS
            )

            print(
                f"              actual: "
                f"| {create_val:16.9f} "
                f"| {start_val:16.9f} "
                f"| {t_arr_val:16.9f} "
                f"| {t_send_val:16.9f} "
                f"| {targ_arr_val:16.9f} "
                f"| {targ_ret_val:16.9f} |"
            )

            # build line 3

            create_val = (
                self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
                    test_num
                ][IntervalPath.CREATE][IntervalCat.DIFF]
                * NS_2_SECS
            )

            start_val = (
                self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
                    test_num
                ][IntervalPath.START][IntervalCat.DIFF]
                * NS_2_SECS
            )

            t_arr_val = (
                self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
                    test_num
                ][IntervalPath.THROTTLE_ARRIVAL][IntervalCat.DIFF]
                * NS_2_SECS
            )

            t_send_val = (
                self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
                    test_num
                ][IntervalPath.THROTTLE_SEND][IntervalCat.DIFF]
                * NS_2_SECS
            )

            targ_arr_val = (
                self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
                    test_num
                ][IntervalPath.TARGET_ARRIVAL][IntervalCat.DIFF]
                * NS_2_SECS
            )

            targ_ret_val = (
                self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
                    test_num
                ][IntervalPath.TARGET_RETURN][IntervalCat.DIFF]
                * NS_2_SECS
            )

            print(
                f"          difference: "
                f"| {create_val:16.9f} "
                f"| {start_val:16.9f} "
                f"| {t_arr_val:16.9f} "
                f"| {t_send_val:16.9f} "
                f"| {targ_arr_val:16.9f} "
                f"| {targ_ret_val:16.9f} |"
            )

            # build line 4

            create_val = self.path_interval_metrics.zero_path_intervals[
                StateCat.RESULTS
            ][test_num][IntervalPath.CREATE][IntervalCat.RATIO]

            start_val = self.path_interval_metrics.zero_path_intervals[
                StateCat.RESULTS
            ][test_num][IntervalPath.START][IntervalCat.RATIO]

            t_arr_val = self.path_interval_metrics.zero_path_intervals[
                StateCat.RESULTS
            ][test_num][IntervalPath.THROTTLE_ARRIVAL][IntervalCat.RATIO]

            t_send_val = self.path_interval_metrics.zero_path_intervals[
                StateCat.RESULTS
            ][test_num][IntervalPath.THROTTLE_SEND][IntervalCat.RATIO]

            targ_arr_val = self.path_interval_metrics.zero_path_intervals[
                StateCat.RESULTS
            ][test_num][IntervalPath.TARGET_ARRIVAL][IntervalCat.RATIO]

            targ_ret_val = self.path_interval_metrics.zero_path_intervals[
                StateCat.RESULTS
            ][test_num][IntervalPath.TARGET_RETURN][IntervalCat.RATIO]

            print(
                f"               ratio: "
                f"| {create_val:16.9f} "
                f"| {start_val:16.9f} "
                f"| {t_arr_val:16.9f} "
                f"| {t_send_val:16.9f} "
                f"| {targ_arr_val:16.9f} "
                f"| {targ_ret_val:16.9f} |"
            )

            # build line 5

            print(
                f"     total run ratio: "
                f"| {self.total_run_create_mean_intervals.interval_diff_ratio:16.9f} "
                f"| {self.total_run_start_mean_intervals.interval_diff_ratio:16.9f} "
                f"| {self.total_run_throttle_arrival_mean_intervals.interval_diff_ratio:16.9f} "
                f"| {self.total_run_throttle_send_mean_intervals.interval_diff_ratio:16.9f} "
                f"| {self.total_run_target_arrival_mean_intervals.interval_diff_ratio:16.9f} "
                f"| {self.total_run_target_return_mean_intervals.interval_diff_ratio:16.9f} |"
            )
            # build line 6
            create_r_diff = (
                create_val / self.total_run_create_mean_intervals.interval_diff_ratio
            )
            start_r_diff = (
                start_val / self.total_run_start_mean_intervals.interval_diff_ratio
            )
            t_arr_r_diff = (
                t_arr_val
                / self.total_run_throttle_arrival_mean_intervals.interval_diff_ratio
            )
            t_send_r_diff = (
                t_send_val
                / self.total_run_throttle_send_mean_intervals.interval_diff_ratio
            )
            targ_arr_r_diff = (
                targ_arr_val
                / self.total_run_target_arrival_mean_intervals.interval_diff_ratio
            )
            targ_ret_r_diff = (
                targ_ret_val
                / self.total_run_target_return_mean_intervals.interval_diff_ratio
            )

            print(
                f"          ratio diff: "
                f"| {create_r_diff:16.9f} "
                f"| {start_r_diff:16.9f} "
                f"| {t_arr_r_diff:16.9f} "
                f"| {t_send_r_diff:16.9f} "
                f"| {targ_arr_r_diff:16.9f} "
                f"| {targ_ret_r_diff:16.9f} |"
            )

    ####################################################################
    # process_request_items
    ####################################################################
    @staticmethod
    def get_max_deviation_from_zero(current_max: float, new_value: float) -> float:
        if abs(new_value) > abs(current_max):
            return abs(new_value)

        return current_max

    ####################################################################
    # process_total_run_mean_intervals
    ####################################################################
    def process_total_run_mean_intervals(self) -> None:

        ################################################################
        # create
        ################################################################
        for test_num in range(1, self.path_interval_metrics.test_num + 1):
            ############################################################
            # create
            ############################################################
            self.total_run_create_mean_intervals.sum_expected_interval_ns += (
                self.path_interval_metrics.zero_path_intervals
            )[StateCat.RESULTS][test_num][IntervalPath.CREATE][IntervalCat.EXPECTED]

            self.total_run_create_mean_intervals.sum_actual_interval_ns += (
                self.path_interval_metrics.zero_path_intervals
            )[StateCat.RESULTS][test_num][IntervalPath.CREATE][IntervalCat.ACTUAL]

            ############################################################
            # start
            ############################################################
            self.total_run_start_mean_intervals.sum_expected_interval_ns += (
                self.path_interval_metrics.zero_path_intervals
            )[StateCat.RESULTS][test_num][IntervalPath.START][IntervalCat.EXPECTED]

            self.total_run_start_mean_intervals.sum_actual_interval_ns += (
                self.path_interval_metrics.zero_path_intervals
            )[StateCat.RESULTS][test_num][IntervalPath.START][IntervalCat.ACTUAL]

            ############################################################
            # throttle arrival
            ############################################################
            self.total_run_throttle_arrival_mean_intervals.sum_expected_interval_ns += (
                self.path_interval_metrics.zero_path_intervals
            )[StateCat.RESULTS][test_num][IntervalPath.THROTTLE_ARRIVAL][
                IntervalCat.EXPECTED
            ]

            self.total_run_throttle_arrival_mean_intervals.sum_actual_interval_ns += (
                self.path_interval_metrics.zero_path_intervals
            )[StateCat.RESULTS][test_num][IntervalPath.THROTTLE_ARRIVAL][
                IntervalCat.ACTUAL
            ]

            ############################################################
            # throttle send
            ############################################################
            self.total_run_throttle_send_mean_intervals.sum_expected_interval_ns += (
                self.path_interval_metrics.zero_path_intervals
            )[StateCat.RESULTS][test_num][IntervalPath.THROTTLE_SEND][
                IntervalCat.EXPECTED
            ]

            self.total_run_throttle_send_mean_intervals.sum_actual_interval_ns += (
                self.path_interval_metrics.zero_path_intervals
            )[StateCat.RESULTS][test_num][IntervalPath.THROTTLE_SEND][
                IntervalCat.ACTUAL
            ]

            ############################################################
            # target arrival
            ############################################################
            self.total_run_target_arrival_mean_intervals.sum_expected_interval_ns += (
                self.path_interval_metrics.zero_path_intervals
            )[StateCat.RESULTS][test_num][IntervalPath.TARGET_ARRIVAL][
                IntervalCat.EXPECTED
            ]

            self.total_run_target_arrival_mean_intervals.sum_actual_interval_ns += (
                self.path_interval_metrics.zero_path_intervals
            )[StateCat.RESULTS][test_num][IntervalPath.TARGET_ARRIVAL][
                IntervalCat.ACTUAL
            ]

            ############################################################
            # target return
            ############################################################
            self.total_run_target_return_mean_intervals.sum_expected_interval_ns += (
                self.path_interval_metrics.zero_path_intervals
            )[StateCat.RESULTS][test_num][IntervalPath.TARGET_RETURN][
                IntervalCat.EXPECTED
            ]

            self.total_run_target_return_mean_intervals.sum_actual_interval_ns += (
                self.path_interval_metrics.zero_path_intervals
            )[StateCat.RESULTS][test_num][IntervalPath.TARGET_RETURN][
                IntervalCat.ACTUAL
            ]

        self.total_run_create_mean_intervals.set_values(
            num_values=self.path_interval_metrics.test_num
        )
        self.total_run_start_mean_intervals.set_values(
            num_values=self.path_interval_metrics.test_num
        )
        self.total_run_throttle_arrival_mean_intervals.set_values(
            num_values=self.path_interval_metrics.test_num
        )
        self.total_run_throttle_send_mean_intervals.set_values(
            num_values=self.path_interval_metrics.test_num
        )
        self.total_run_target_arrival_mean_intervals.set_values(
            num_values=self.path_interval_metrics.test_num
        )
        self.total_run_target_return_mean_intervals.set_values(
            num_values=self.path_interval_metrics.test_num
        )

    ####################################################################
    # save_results
    ####################################################################
    def save_results(
        self,
        stats: MeanIntervals,
        path: IntervalPath,
    ) -> None:

        self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
            self.path_interval_metrics.test_num
        ][path][IntervalCat.EXPECTED] = stats.mean_expected_interval_ns

        self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
            self.path_interval_metrics.test_num
        ][path][IntervalCat.ACTUAL] = stats.mean_actual_interval_ns

        self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
            self.path_interval_metrics.test_num
        ][path][IntervalCat.DIFF] = stats.interval_diff_ns

        self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
            self.path_interval_metrics.test_num
        ][path][IntervalCat.RATIO] = stats.interval_diff_ratio

        # print(f"*** save results: {self.path_interval_metrics.test_num=}, {path=}")
        # print(
        #     self.path_interval_metrics.zero_path_intervals[StateCat.RESULTS][
        #         self.path_interval_metrics.test_num
        #     ][path]
        # )

    ####################################################################
    # load_mean_intervals
    ####################################################################
    def load_mean_intervals(self) -> None:

        ################################################################
        # create
        ################################################################
        self.path_interval_metrics.expected_path_overhead[
            self.thread_count.value, self.throttle_mode.value, IntervalPath.CREATE.value
        ] = self.create_mean_intervals.mean_actual_interval_ns

        ################################################################
        # start
        ################################################################
        self.path_interval_metrics.expected_path_overhead[
            self.thread_count.value, self.throttle_mode.value, IntervalPath.START.value
        ] = self.start_mean_intervals.mean_actual_interval_ns

        ################################################################
        # throttle arrival
        ################################################################
        self.path_interval_metrics.expected_path_overhead[
            self.thread_count.value,
            self.throttle_mode.value,
            IntervalPath.THROTTLE_ARRIVAL.value,
        ] = self.throttle_arrival_mean_intervals.mean_actual_interval_ns

        ################################################################
        # throttle send
        ################################################################
        self.path_interval_metrics.expected_path_overhead[
            self.thread_count.value,
            self.throttle_mode.value,
            IntervalPath.THROTTLE_SEND.value,
        ] = self.throttle_send_mean_intervals.mean_actual_interval_ns

        ################################################################
        # target arrival
        ################################################################
        self.path_interval_metrics.expected_path_overhead[
            self.thread_count.value,
            self.throttle_mode.value,
            IntervalPath.TARGET_ARRIVAL.value,
        ] = self.target_arrival_mean_intervals.mean_actual_interval_ns

        ################################################################
        # target return
        ################################################################
        self.path_interval_metrics.expected_path_overhead[
            self.thread_count.value,
            self.throttle_mode.value,
            IntervalPath.TARGET_RETURN.value,
        ] = self.target_return_mean_intervals.mean_actual_interval_ns

        print(
            "\nload mean intervals: expected_path_overhead np array:\n",
            self.path_interval_metrics.expected_path_overhead,
        )

    ####################################################################
    # request0c
    ####################################################################
    async def async_request0c(self, request_item: RequestItem) -> int:
        return self.request0c(request_item)

    def request0c(self, request_item: RequestItem) -> int:
        """Request0 target.

        Returns:
            the index reflected back

        Notes:
              1) this code is serialized by the throttle lock

        """
        request_item = self.set_idx_and_times(request_item=request_item)
        if request_item.target_delay_time_ns > 0:
            Pauser().pause_ns(request_item.target_delay_time_ns)

        return self.idx

    ####################################################################
    # request0b
    ####################################################################
    async def async_request0b(self) -> int:
        request_item = self.set_idx_and_times()  # ruff: ignore[no-indented-block]
        assert request_item.req_id == self.idx
        if request_item.target_delay_time_ns > 0:
            await asyncio.sleep(request_item.target_delay_time_ns * NS_2_SECS)
        return request_item.req_id

    def request0b(self) -> int:
        """Request0 target.

        Returns:
            the index reflected back

        Notes:
              1) this code is serialized by the throttle lock

        """
        request_item = self.set_idx_and_times()
        assert request_item.req_id == self.idx
        if request_item.target_delay_time_ns > 0:
            Pauser().pause_ns(request_item.target_delay_time_ns)
        return request_item.req_id

    ####################################################################
    # request1b
    ####################################################################
    async def async_request1b(self, req_id: int) -> int:
        request_item = self.set_idx_and_times()
        assert request_item.req_id == self.idx
        assert req_id == request_item.req_id
        if request_item.target_delay_time_ns > 0:
            await asyncio.sleep(request_item.target_delay_time_ns * NS_2_SECS)
        return request_item.req_id

    def request1b(self, req_id: int) -> int:
        """Request1 target.

        Args:
            req_id: the req_id in the request

        Returns:
            the index reflected back

        """
        request_item = self.set_idx_and_times()
        assert request_item.req_id == self.idx
        assert req_id == request_item.req_id
        if request_item.target_delay_time_ns > 0:
            Pauser().pause_ns(request_item.target_delay_time_ns)
        return request_item.req_id

    ####################################################################
    # request2b
    ####################################################################
    async def async_request2b(self, req_id: int, reqs_per_sec: float) -> int:
        request_item = self.set_idx_and_times()
        assert req_id == request_item.req_id
        assert reqs_per_sec == self.reqs_per_sec
        if request_item.target_delay_time_ns > 0:
            await asyncio.sleep(request_item.target_delay_time_ns * NS_2_SECS)
        return request_item.req_id

    # def request2b(self, idx: int, requests: int,
    # obtained_nowait: bool) -> int:
    def request2b(self, req_id: int, reqs_per_sec: float) -> int:
        """Request2 target.

        Args:
            req_id: the req_id in the request
            reqs_per_sec: number of requests per second for the throttle

        Returns:
            the index reflected back

        """
        request_item = self.set_idx_and_times()
        assert req_id == request_item.req_id
        assert reqs_per_sec == self.reqs_per_sec
        if request_item.target_delay_time_ns > 0:
            Pauser().pause_ns(request_item.target_delay_time_ns)
        return request_item.req_id

    ####################################################################
    # request3b
    ####################################################################
    async def async_request3b(self, *, req_id: int) -> int:
        request_item = self.set_idx_and_times()
        assert req_id == request_item.req_id
        if request_item.target_delay_time_ns > 0:
            await asyncio.sleep(request_item.target_delay_time_ns * NS_2_SECS)
        return request_item.req_id

    def request3b(self, *, req_id: int) -> int:
        """Request3 target.

        Args:
            req_id: the req_id in the request

        Returns:
            the index reflected back

        """
        request_item = self.set_idx_and_times()
        assert req_id == request_item.req_id
        if request_item.target_delay_time_ns > 0:
            Pauser().pause_ns(request_item.target_delay_time_ns)
        return request_item.req_id

    ####################################################################
    # request4b
    ####################################################################
    async def async_request4b(self, *, req_id: int, send_interval: float) -> int:
        request_item = self.set_idx_and_times()
        assert req_id == request_item.req_id
        assert send_interval == self.send_interval
        if request_item.target_delay_time_ns > 0:
            await asyncio.sleep(request_item.target_delay_time_ns * NS_2_SECS)
        return request_item.req_id

    def request4b(self, *, req_id: int, send_interval: float) -> int:
        """Request4 target.

        Args:
            req_id: the req_id in the request
            send_interval: the interval used between requests

        Returns:
            the index reflected back

        """
        request_item = self.set_idx_and_times()
        assert req_id == request_item.req_id
        assert send_interval == self.send_interval
        if request_item.target_delay_time_ns > 0:
            Pauser().pause_ns(request_item.target_delay_time_ns)
        return request_item.req_id

    ####################################################################
    # request5b
    ####################################################################
    async def async_request5b(self, req_id: int, *, send_interval: float) -> int:
        request_item = self.set_idx_and_times()
        assert req_id == request_item.req_id
        assert send_interval == self.send_interval
        if request_item.target_delay_time_ns > 0:
            await asyncio.sleep(request_item.target_delay_time_ns * NS_2_SECS)
        return request_item.req_id

    def request5b(self, req_id: int, *, send_interval: float) -> int:
        """Request5 target.

        Args:
            req_id: the req_id in the request
            send_interval: the interval used between requests

        Returns:
            the index reflected back

        """
        request_item = self.set_idx_and_times()
        assert req_id == request_item.req_id
        assert send_interval == self.send_interval
        if request_item.target_delay_time_ns > 0:
            Pauser().pause_ns(request_item.target_delay_time_ns)
        return request_item.req_id

    ####################################################################
    # request6b
    ####################################################################
    async def async_request6b(
        self,
        req_id: int,
        reqs_per_sec: float,
        *,
        bucket_size: float,
        send_interval: float,
    ) -> int:
        request_item = self.set_idx_and_times()
        assert req_id == request_item.req_id
        assert reqs_per_sec == self.reqs_per_sec
        assert bucket_size == self.bucket_size
        assert send_interval == self.send_interval
        if request_item.target_delay_time_ns > 0:
            await asyncio.sleep(request_item.target_delay_time_ns * NS_2_SECS)
        return request_item.req_id

    def request6b(
        self,
        req_id: int,
        reqs_per_sec: float,
        *,
        bucket_size: float,
        send_interval: float,
    ) -> int:
        """Request5 target.

        Args:
            req_id: the req_id in the request
            reqs_per_sec: number of requests per second for the throttle
            bucket_size: bucket size for throttle
            send_interval: the interval used between requests

        Returns:
            the index reflected back

        """
        request_item = self.set_idx_and_times()
        assert req_id == request_item.req_id
        assert reqs_per_sec == self.reqs_per_sec
        assert bucket_size == self.bucket_size
        assert send_interval == self.send_interval
        if request_item.target_delay_time_ns > 0:
            Pauser().pause_ns(request_item.target_delay_time_ns)
        return request_item.req_id


########################################################################
# TestThrottleDocstrings class
########################################################################
class TestThrottleDocstrings:
    """Class TestThrottleDocstrings."""

    ####################################################################
    # test_throttle_example_1
    ####################################################################
    @staticmethod
    def test_throttle_example_1(capsys: pytest.CaptureFixture[str]) -> None:
        """Method test_throttle_example_1.

        Args:
            capsys: pytest fixture to capture print output

        """
        hdr_str = ":Example 1: Throttle at 1 requests per second:"
        flowers(hdr_str)

        import time

        from scottbrian_throttle.throttle import throttle

        @throttle
        def func1(request_number: int, time_of_start: float) -> str:
            return (
                f"request {request_number} sent at elapsed time: "
                f"{time.time() - time_of_start:0.1f}"
            )

        start_time = time.time()
        for idx in range(10):
            ret_val = func1(idx, start_time)
            print(ret_val)

        flower_str = ("*" * (len(hdr_str) + 4)) + "\n"

        expected_result = "\n" + flower_str
        expected_result += f"* {hdr_str} *\n"
        expected_result += flower_str
        expected_result += "request 0 sent at elapsed time: 0.0\n"
        expected_result += "request 1 sent at elapsed time: 1.0\n"
        expected_result += "request 2 sent at elapsed time: 2.0\n"
        expected_result += "request 3 sent at elapsed time: 3.0\n"
        expected_result += "request 4 sent at elapsed time: 4.0\n"
        expected_result += "request 5 sent at elapsed time: 5.0\n"
        expected_result += "request 6 sent at elapsed time: 6.0\n"
        expected_result += "request 7 sent at elapsed time: 7.0\n"
        expected_result += "request 8 sent at elapsed time: 8.0\n"
        expected_result += "request 9 sent at elapsed time: 9.0\n"

        captured = capsys.readouterr().out

        assert captured == expected_result

    ####################################################################
    # test_throttle_example_2
    ####################################################################
    @staticmethod
    def test_throttle_example_2(capsys: pytest.CaptureFixture[str]) -> None:
        """Method test_throttle_example_2.

        Args:
            capsys: pytest fixture to capture print output

        """
        hdr_str = ":Example 2: Throttle at 2 requests per second:"
        flowers(hdr_str)

        import time

        from scottbrian_throttle.throttle import throttle

        @throttle(reqs_per_sec=2)
        def func2(request_number: int, time_of_start: float) -> str:
            return (
                f"request {request_number} sent at elapsed time: "
                f"{time.time() - time_of_start:0.1f}"
            )

        start_time = time.time()
        for idx in range(10):
            ret_val = func2(idx, start_time)
            print(ret_val)

        flower_str = ("*" * (len(hdr_str) + 4)) + "\n"

        expected_result = "\n" + flower_str
        expected_result += f"* {hdr_str} *\n"
        expected_result += flower_str
        expected_result += "request 0 sent at elapsed time: 0.0\n"
        expected_result += "request 1 sent at elapsed time: 0.5\n"
        expected_result += "request 2 sent at elapsed time: 1.0\n"
        expected_result += "request 3 sent at elapsed time: 1.5\n"
        expected_result += "request 4 sent at elapsed time: 2.0\n"
        expected_result += "request 5 sent at elapsed time: 2.5\n"
        expected_result += "request 6 sent at elapsed time: 3.0\n"
        expected_result += "request 7 sent at elapsed time: 3.5\n"
        expected_result += "request 8 sent at elapsed time: 4.0\n"
        expected_result += "request 9 sent at elapsed time: 4.5\n"

        time.sleep(1)
        captured = capsys.readouterr().out

        assert captured == expected_result

    ####################################################################
    # test_throttle_example_3
    ####################################################################
    @staticmethod
    def test_throttle_example_3(capsys: pytest.CaptureFixture[str]) -> None:
        """Method test_throttle_example_3.

        Args:
            capsys: pytest fixture to capture print output

        """
        hdr_str = ":Example 3: throttle with async function in asyncio environment:"
        flowers(hdr_str)

        import asyncio
        import time

        from scottbrian_throttle.throttle import throttle

        @throttle(reqs_per_sec=2)
        async def func3(request_number: int, time_of_start: float) -> None:  # ruff: ignore[unused-async]
            print(
                f"request {request_number} sent at elapsed time: "
                f"{time.time() - time_of_start:0.1f}",
            )

        async def main_loop() -> None:
            start_time = time.time()
            for idx in range(10):
                await func3(idx, start_time)

        asyncio.run(main_loop())

        flower_str = ("*" * (len(hdr_str) + 4)) + "\n"

        expected_result = "\n" + flower_str
        expected_result += f"* {hdr_str} *\n"
        expected_result += flower_str
        expected_result += "request 0 sent at elapsed time: 0.0\n"
        expected_result += "request 1 sent at elapsed time: 0.5\n"
        expected_result += "request 2 sent at elapsed time: 1.0\n"
        expected_result += "request 3 sent at elapsed time: 1.5\n"
        expected_result += "request 4 sent at elapsed time: 2.0\n"
        expected_result += "request 5 sent at elapsed time: 2.5\n"
        expected_result += "request 6 sent at elapsed time: 3.0\n"
        expected_result += "request 7 sent at elapsed time: 3.5\n"
        expected_result += "request 8 sent at elapsed time: 4.0\n"
        expected_result += "request 9 sent at elapsed time: 4.5\n"

        time.sleep(1)
        captured = capsys.readouterr().out

        assert captured == expected_result

    ####################################################################
    # test_throttle_example_4
    ####################################################################
    @staticmethod
    def test_throttle_example_4(capsys: pytest.CaptureFixture[str]) -> None:
        """Method test_throttle_example_4.

        Args:
            capsys: pytest fixture to capture print output

        """
        hdr_str = ":Example 4: throttle with non-async function in asyncio environment:"
        flowers(hdr_str)

        import asyncio
        import time

        from scottbrian_throttle.throttle import throttle

        @throttle(reqs_per_sec=2)
        def func4(request_number: int, time_of_start: float) -> None:
            print(
                f"request {request_number} sent at elapsed time: "
                f"{time.time() - time_of_start:0.1f}",
            )

        async def main_loop() -> None:
            start_time = time.time()
            for idx in range(10):
                await asyncio.to_thread(func4, idx, start_time)

        asyncio.run(main_loop())

        flower_str = ("*" * (len(hdr_str) + 4)) + "\n"

        expected_result = "\n" + flower_str
        expected_result += f"* {hdr_str} *\n"
        expected_result += flower_str
        expected_result += "request 0 sent at elapsed time: 0.0\n"
        expected_result += "request 1 sent at elapsed time: 0.5\n"
        expected_result += "request 2 sent at elapsed time: 1.0\n"
        expected_result += "request 3 sent at elapsed time: 1.5\n"
        expected_result += "request 4 sent at elapsed time: 2.0\n"
        expected_result += "request 5 sent at elapsed time: 2.5\n"
        expected_result += "request 6 sent at elapsed time: 3.0\n"
        expected_result += "request 7 sent at elapsed time: 3.5\n"
        expected_result += "request 8 sent at elapsed time: 4.0\n"
        expected_result += "request 9 sent at elapsed time: 4.5\n"

        time.sleep(1)
        captured = capsys.readouterr().out

        assert captured == expected_result

    ####################################################################
    # test_throttle_example_5
    ####################################################################
    @staticmethod
    def test_throttle_example_5(capsys: pytest.CaptureFixture[str]) -> None:
        """Method test_throttle_example_5.

        Args:
            capsys: pytest fixture to capture print output

        """
        hdr_str = ":Example 5: throttle with convert to async in asyncio environment:"
        flowers(hdr_str)

        import asyncio
        import time

        from scottbrian_throttle.throttle import throttle

        @throttle(reqs_per_sec=2, convert_to_async=True)
        def func5(request_number: int, time_of_start: float) -> None:
            print(
                f"request {request_number} sent at elapsed time: "
                f"{time.time() - time_of_start:0.1f}",
            )

        async def main_loop() -> None:
            start_time = time.time()
            for idx in range(10):
                await func5(idx, start_time)

        asyncio.run(main_loop())

        flower_str = ("*" * (len(hdr_str) + 4)) + "\n"

        expected_result = "\n" + flower_str
        expected_result += f"* {hdr_str} *\n"
        expected_result += flower_str
        expected_result += "request 0 sent at elapsed time: 0.0\n"
        expected_result += "request 1 sent at elapsed time: 0.5\n"
        expected_result += "request 2 sent at elapsed time: 1.0\n"
        expected_result += "request 3 sent at elapsed time: 1.5\n"
        expected_result += "request 4 sent at elapsed time: 2.0\n"
        expected_result += "request 5 sent at elapsed time: 2.5\n"
        expected_result += "request 6 sent at elapsed time: 3.0\n"
        expected_result += "request 7 sent at elapsed time: 3.5\n"
        expected_result += "request 8 sent at elapsed time: 4.0\n"
        expected_result += "request 9 sent at elapsed time: 4.5\n"

        time.sleep(1)
        captured = capsys.readouterr().out

        assert captured == expected_result

    ####################################################################
    # test_throttle_example_6
    ####################################################################
    @staticmethod
    def test_throttle_example_6(capsys: pytest.CaptureFixture[str]) -> None:
        """Method test_throttle_example_6.

        Args:
            capsys: pytest fixture to capture print output

        """
        hdr_str = ":Example 6: Throttle with a *bucket_size* of 3:"
        flowers(hdr_str)

        import time

        from scottbrian_throttle.throttle import throttle

        @throttle(reqs_per_sec=2, bucket_size=3)
        def func4(request_number: int, time_of_start: float) -> None:
            print(
                f"request {request_number} sent at elapsed time: "
                f"{time.time() - time_of_start:0.1f}",
            )

        start_time = time.time()
        for idx in range(10):
            func4(idx, start_time)

        flower_str = ("*" * (len(hdr_str) + 4)) + "\n"

        expected_result = "\n" + flower_str
        expected_result += f"* {hdr_str} *\n"
        expected_result += flower_str
        expected_result += "request 0 sent at elapsed time: 0.0\n"
        expected_result += "request 1 sent at elapsed time: 0.0\n"
        expected_result += "request 2 sent at elapsed time: 0.0\n"
        expected_result += "request 3 sent at elapsed time: 0.5\n"
        expected_result += "request 4 sent at elapsed time: 1.0\n"
        expected_result += "request 5 sent at elapsed time: 1.5\n"
        expected_result += "request 6 sent at elapsed time: 2.0\n"
        expected_result += "request 7 sent at elapsed time: 2.5\n"
        expected_result += "request 8 sent at elapsed time: 3.0\n"
        expected_result += "request 9 sent at elapsed time: 3.5\n"

        captured = capsys.readouterr().out

        assert captured == expected_result

    ####################################################################
    # test_throttle_example_t1
    ####################################################################
    @staticmethod
    def test_throttle_example_t1(capsys: pytest.CaptureFixture[str]) -> None:
        """Method test_throttle_example_t1.

        Args:
            capsys: pytest fixture to capture print output

        """
        hdr_str = ":Example 1: call __repr__ for Throttle"
        flowers(hdr_str)

        from scottbrian_throttle.throttle import throttle

        @throttle(reqs_per_sec=0.5)
        def func1(request_number: int, time_of_start: float) -> None:
            pass

        print(repr(func1.throttle))

        flower_str = ("*" * (len(hdr_str) + 4)) + "\n"

        expected_result = "\n" + flower_str
        expected_result += f"* {hdr_str} *\n"
        expected_result += flower_str
        expected_result += (
            "Throttle(reqs_per_sec=0.5, bucket_size=1.0, "
            "convert_to_async=False, name=func1)\n"
        )

        captured = capsys.readouterr().out

        assert captured == expected_result
