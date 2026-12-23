"""LangGraph wiring for the NDR rescue agent."""

from functools import partial

from langgraph.graph import END, START, StateGraph

from app.agent import nodes
from app.agent.state import AgentState


def build_agent_graph(
    llm: nodes.LLMCallable = nodes.openai_llm,
    load: nodes.LoadFn | None = None,
    save: nodes.SaveFn | None = None,
    execute: nodes.ExecuteFn | None = None,
) -> StateGraph:
    """Build the graph. Pass a fake `llm` in tests; run the compiled graph with `ainvoke`.

    Without `execute`, TMS actions are only recorded.
    """
    graph = StateGraph(AgentState)
    graph.add_node("load_state", partial(nodes.load_state, load=load))
    graph.add_node("pre_safety_stop", nodes.pre_safety_stop)
    graph.add_node("llm_extract", partial(nodes.llm_extract, llm=llm))
    graph.add_node("policy_check", nodes.policy_check)
    graph.add_node("clarify_missing", nodes.clarify_missing)
    graph.add_node("tool_call", partial(nodes.tool_call, execute=execute))
    graph.add_node("reply_generator", partial(nodes.reply_generator, llm=llm))
    graph.add_node("persist_state", partial(nodes.persist_state, save=save))

    graph.add_edge(START, "load_state")
    graph.add_edge("load_state", "pre_safety_stop")
    graph.add_conditional_edges(
        "pre_safety_stop", nodes.route_after_safety, ["llm_extract", "persist_state"]
    )
    graph.add_edge("llm_extract", "policy_check")
    graph.add_conditional_edges(
        "policy_check", nodes.route_after_policy, ["clarify_missing", "tool_call"]
    )
    graph.add_edge("clarify_missing", "reply_generator")
    graph.add_edge("tool_call", "reply_generator")
    graph.add_edge("reply_generator", "persist_state")
    graph.add_node("sync_opt_out", partial(nodes.sync_opt_out, execute=execute))
    graph.add_conditional_edges("persist_state", nodes.route_after_persist, ["sync_opt_out", END])
    graph.add_edge("sync_opt_out", END)
    return graph


def compile_agent_graph(
    llm: nodes.LLMCallable = nodes.openai_llm,
    load: nodes.LoadFn | None = None,
    save: nodes.SaveFn | None = None,
    execute: nodes.ExecuteFn | None = None,
):
    """Compile the runnable agent graph."""
    return build_agent_graph(llm, load, save, execute).compile()
