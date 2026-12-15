"""所有测试共用的隔离设置：测试永远碰不到真实数据，也不会联网。

pytest 会在加载任何测试文件之前先加载这个文件，所以这里设置的环境变量
在 `app.main` 被导入时已经生效。

1. 数据目录：`app.main`（以及 app/jobs/*）默认用项目里的 `data/`；在 VPS 上
   那就是正式数据。这里把 WARROOM_DATA_DIR / MARKET_CACHE_PATH 指到一个临时
   文件夹，测试结束后删除。测试需要的数据都由测试自己造，不依赖真实数据。
2. 禁止联网：只允许连本机。哪个测试想连外网会立刻报错，而不是在后台偷偷
   调用同花顺接口、消耗额度、把接口返回的数据写进缓存。
3. 同花顺接口：`MarketDataService._provider()` 在测试里直接抛 MarketDataError，
   走代码自己的"接口不可用"分支，不会去重试等待。需要接口数据的测试，像以前
   一样自己设置 `service._rest_provider = Mock()` 即可。
"""
import atexit
import os
import shutil
import socket
import tempfile

_TEST_DATA_DIR = tempfile.mkdtemp(prefix="warroom-tests-")
os.environ["WARROOM_DATA_DIR"] = _TEST_DATA_DIR
os.environ["MARKET_CACHE_PATH"] = os.path.join(_TEST_DATA_DIR, "market-cache.duckdb")
os.environ["MARKET_CACHE_WRITABLE"] = "true"
atexit.register(shutil.rmtree, _TEST_DATA_DIR, ignore_errors=True)


_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}
_original_connect = socket.socket.connect


def _connect_local_only(self, address, *args, **kwargs):
    if self.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple):
        if address[0] not in _LOCAL_HOSTS:
            raise OSError(f"测试中禁止联网（尝试连接 {address[0]}）：请用 Mock 代替真实接口")
    return _original_connect(self, address, *args, **kwargs)


socket.socket.connect = _connect_local_only


from app.services.market_data import MarketDataError, MarketDataService  # noqa: E402

_original_provider = MarketDataService._provider


def _provider_without_network(self):
    if self._rest_provider is None:
        raise MarketDataError("测试中没有同花顺接口：需要接口数据的测试请设置 service._rest_provider = Mock()")
    return _original_provider(self)


MarketDataService._provider = _provider_without_network
