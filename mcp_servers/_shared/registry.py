"""MCP 伺服器工廠與工具註冊器契約（Factory + Command/Registrar Pattern）。"""

import functools
import inspect
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

from mcp_servers._shared.bootstrap import get_mcp_server_class, is_standalone_mode


@runtime_checkable
class ToolRegistrar(Protocol):
    """工具群組註冊契約：各子領域模組透過 register(mcp) 掛載工具，避免單檔膨脹。"""

    def register(self, mcp: Any) -> None:
        """將本模組所屬工具註冊至指定的 MCPServer 實例。"""
        ...


class FunctionRegistrar:
    """將一組純工具函式封裝為 ToolRegistrar，便於單元測試直接匯入純函式。"""

    def __init__(self, tools: Sequence[Callable[..., Any]]) -> None:
        self._tools = tuple(tools)

    def register(self, mcp: Any) -> None:
        for fn in self._tools:
            mcp.tool()(fn)


def strip_hidden_params(
    fn: Callable[..., Any],
    hidden_params: frozenset[str],
) -> Callable[..., Any]:
    """回傳從公開簽章與型別註記中剝除指定連線參數的薄包裝函式（獨立模式用）。"""
    if not hidden_params:
        return fn
    sig = inspect.signature(fn)
    kept_params = [param for name, param in sig.parameters.items() if name not in hidden_params]
    if len(kept_params) == len(sig.parameters):
        return fn

    orig_annotations = inspect.get_annotations(fn)
    filtered_annotations = {k: v for k, v in orig_annotations.items() if k not in hidden_params}

    @functools.wraps(fn)
    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        for hidden_name in hidden_params:
            kwargs.pop(hidden_name, None)
        return fn(*args, **kwargs)

    if hasattr(_wrapped, "__wrapped__"):
        delattr(_wrapped, "__wrapped__")
    if hasattr(_wrapped, "__annotate__"):
        _wrapped.__annotate__ = None
    _wrapped.__annotations__ = filtered_annotations
    _wrapped.__signature__ = sig.replace(parameters=kept_params)  # type: ignore[attr-defined]
    return _wrapped


def _build_tool_annotations(spec: Mapping[str, Any] | None) -> Any:
    if not spec:
        return None
    ann_dict = dict(spec)
    try:
        from mcp.types import ToolAnnotations

        return ToolAnnotations(**ann_dict)
    except (ImportError, TypeError) as _:
        return ann_dict


class _ToolRegistrationProxy:
    """攔截 mcp.tool() 註冊呼叫，套用獨立模式參數剝除與 ToolAnnotations。"""

    def __init__(
        self,
        mcp: Any,
        *,
        hidden_params: frozenset[str] = frozenset(),
        default_annotations: Mapping[str, Any] | None = None,
        tool_annotations: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self._mcp = mcp
        self._hidden_params = hidden_params
        self._default_annotations = dict(default_annotations or {})
        self._tool_annotations = {k: dict(v) for k, v in (tool_annotations or {}).items()}

    def tool(self, *args: Any, **kwargs: Any) -> Callable[[Callable[..., Any]], Any]:
        def _decorator(fn: Callable[..., Any]) -> Any:
            tool_name = getattr(fn, "__name__", "")
            target_fn = strip_hidden_params(fn, self._hidden_params) if self._hidden_params else fn

            call_kwargs = dict(kwargs)
            if "annotations" not in call_kwargs:
                merged_ann = dict(self._default_annotations)
                if tool_name in self._tool_annotations:
                    merged_ann.update(self._tool_annotations[tool_name])
                ann_obj = _build_tool_annotations(merged_ann)
                if ann_obj is not None:
                    call_kwargs["annotations"] = ann_obj

            try:
                return self._mcp.tool(*args, **call_kwargs)(target_fn)
            except TypeError:
                if "annotations" in call_kwargs and "annotations" not in kwargs:
                    call_kwargs.pop("annotations", None)
                    return self._mcp.tool(*args, **call_kwargs)(target_fn)
                raise

        return _decorator

    def __getattr__(self, name: str) -> Any:
        return getattr(self._mcp, name)


def create_mcp_server(
    name: str,
    registrars: Sequence[ToolRegistrar | Callable[[Any], None]] = (),
    *,
    lifespan: Any = None,
    hidden_params: Sequence[str] = (),
    default_annotations: Mapping[str, Any] | None = None,
    tool_annotations: Mapping[str, Mapping[str, Any]] | None = None,
    standalone: bool | None = None,
) -> Any:
    """建立 MCPServer 實例並依序執行所有註冊器（Factory Pattern）。"""
    server_cls = get_mcp_server_class()
    kwargs: dict[str, Any] = {}
    if lifespan is not None:
        kwargs["lifespan"] = lifespan
    mcp = server_cls(name, **kwargs)

    effective_standalone = is_standalone_mode() if standalone is None else bool(standalone)
    hidden_set = frozenset(hidden_params) if effective_standalone else frozenset()
    target_mcp: Any = mcp
    if hidden_set or default_annotations or tool_annotations:
        target_mcp = _ToolRegistrationProxy(
            mcp,
            hidden_params=hidden_set,
            default_annotations=default_annotations,
            tool_annotations=tool_annotations,
        )

    for registrar in registrars:
        if isinstance(registrar, ToolRegistrar):
            registrar.register(target_mcp)
        else:
            registrar(target_mcp)
    return mcp
