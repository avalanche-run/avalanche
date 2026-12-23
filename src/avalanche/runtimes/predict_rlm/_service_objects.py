"""Defines a step's connected services as Python objects, inside the sandbox.

Avalanche never imports this file: it sends the source, followed by a call to
``install``, into the sandbox. It may use only the standard library, and the
agent reads the docstrings and messages below.
"""

import inspect
import re


def install(namespace, services):
    """Define one object per service, whose async methods call the host's tools."""
    for service in services:
        namespace[service["object"]] = _service_object(namespace, service)
    # After a hard timeout PredictRLM tells the agent which variables were lost.
    # These come back before its next block, so they are named with its tools.
    namespace.get("__predict_rlm_tool_names__", set()).update(
        service["object"] for service in services
    )


def _service_object(namespace, service):
    tools = service["tools"]
    listing = [f"{tool['method']} - {tool['summary']}" for tool in tools]
    listing.append(f"{service['search']} - Find tools of this service by keyword.")
    kind = type(
        service["object"],
        (),
        {"__doc__": "\n".join([service["title"], "", *listing]), "__module__": "__main__"},
    )
    service_object = kind()
    for tool in tools:
        method = _tool_method(namespace, service["object"], tool)
        setattr(service_object, tool["method"], method.__get__(service_object))
    search = _search_method(service)
    setattr(service_object, service["search"], search.__get__(service_object))
    return service_object


def _tool_method(namespace, object_name, tool):
    names = [name for name, _, _ in tool["parameters"]]

    async def method(self, /, *args, **kwargs):
        if len(args) > len(names):
            raise TypeError(f"{method.__qualname__} takes its arguments by name: {names}")
        given = dict(zip(names, args))
        repeated = sorted(given.keys() & kwargs.keys())
        if repeated:
            raise TypeError(f"{method.__qualname__} got several values for {repeated}")
        return await namespace[tool["function"]](**given, **kwargs)

    itself = "self"
    while itself in (*names, tool["catch_all"]):
        itself = f"_{itself}"
    parameters = [inspect.Parameter(itself, inspect.Parameter.POSITIONAL_ONLY)]
    for name, annotation, required in tool["parameters"]:
        parameters.append(
            inspect.Parameter(
                name,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default=inspect.Parameter.empty if required else None,
                annotation=eval(annotation, {}),
            )
        )
    if tool["catch_all"] is not None:
        parameters.append(inspect.Parameter(tool["catch_all"], inspect.Parameter.VAR_KEYWORD))
    method.__name__ = tool["method"]
    method.__qualname__ = f"{object_name}.{tool['method']}"
    method.__module__ = "__main__"
    method.__doc__ = tool["doc"]
    method.__signature__ = inspect.Signature(parameters)
    return method


def _search_method(service):
    def search_tools(self, keyword: str) -> str:
        """Find tools of this service by keyword, one tool per line.

        A tool matches when its name or description contains every word given.
        """
        words = re.findall(r"\w+", keyword.lower().replace("_", " "))
        found = [
            f"{tool['method']} - {tool['summary']}"
            for tool in service["tools"]
            if all(
                word in f"{tool['method']} {tool['doc']}".lower().replace("_", " ")
                for word in words
            )
        ]
        return "\n".join(found) or f"No tool of {service['object']} matches {keyword!r}."

    search_tools.__name__ = service["search"]
    search_tools.__qualname__ = f"{service['object']}.{service['search']}"
    search_tools.__module__ = "__main__"
    return search_tools
