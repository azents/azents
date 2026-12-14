"""Explicit native SDK types and errors shared by the product browser surface."""

from patchright.async_api import BrowserContext as ChromiumBrowserContext
from patchright.async_api import Dialog as ChromiumDialog
from patchright.async_api import Download as ChromiumDownload
from patchright.async_api import ElementHandle as ChromiumElementHandle
from patchright.async_api import Error as ChromiumError
from patchright.async_api import Frame as ChromiumFrame
from patchright.async_api import JSHandle as ChromiumJSHandle
from patchright.async_api import Page as ChromiumPage
from patchright.async_api import Playwright as ChromiumDriver
from patchright.async_api import TimeoutError as ChromiumTimeoutError

type BrowserContext = ChromiumBrowserContext
type Dialog = ChromiumDialog
type Download = ChromiumDownload
type ElementHandle = ChromiumElementHandle
type Frame = ChromiumFrame
type JSHandle = ChromiumJSHandle
type Page = ChromiumPage
type BrowserDriver = ChromiumDriver
type BrowserSDKError = ChromiumError

BROWSER_SDK_ERRORS = (ChromiumError,)
BROWSER_SDK_TIMEOUTS = (ChromiumTimeoutError,)
