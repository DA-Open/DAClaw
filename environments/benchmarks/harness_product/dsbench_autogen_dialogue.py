"""Execute the upstream notebook chat in an isolated container. The host owns the model."""
from hashlib import sha256
import json
import sys
from unittest.mock import patch


def exchange(item):
    print("DSBENCH_RPC:" + json.dumps(item, ensure_ascii=True), flush=True)
    return json.loads(sys.stdin.readline())


def dialogue(official, prompt, book):
    import autogen
    from autogen.coding import LocalCommandLineCodeExecutor
    from openai.resources.chat.completions import Completions
    from openai.types.chat import ChatCompletion
    records = []
    responses = []
    model = "deepseek-flash"
    execute = LocalCommandLineCodeExecutor.execute_code_blocks

    def checked_execute(self, code_blocks):
        result = execute(self, code_blocks)
        records.append(dict(exit_code=result.exit_code,
                            blocks=[dict(language=c.language, sha256=sha256(c.code.encode()).hexdigest())
                                    for c in code_blocks],
                            output_sha256=sha256(result.output.encode()).hexdigest()))
        return result

    def completion(self, **kwargs):
        messages = kwargs["messages"]
        if kwargs["model"] != model or kwargs.get("temperature") != 0:
            raise ValueError("Unexpected notebook generation settings")
        summary = messages[-1].get("content") == autogen.ConversableAgent.DEFAULT_SUMMARY_PROMPT
        reply = exchange(dict(kind="summary" if summary else "assistant", messages=messages,
                              prompt_sha256=sha256(prompt.encode()).hexdigest(), workbook_sha256=sha256(book.read_bytes()).hexdigest()))
        responses.append(reply["text"])
        return ChatCompletion(id="turn-"+str(len(responses)), created=0, object="chat.completion", model=model,
                              choices=[dict(index=0, finish_reason="stop",
                                            message=dict(role="assistant", content=reply["text"]))],
                              usage=reply["usage"])

    with patch.object(Completions, "create", completion), patch.object(
            LocalCommandLineCodeExecutor, "execute_code_blocks", checked_execute):
        result = official.get_response(prompt, [dict(model=model, api_key="offline-disabled")])
    if not result.summary or result.summary != responses[-1]:
        raise ValueError("Reflection summary mismatch")
    print("DSBENCH_RPC:" + json.dumps(dict(kind="end", execution=records, requests=len(responses),
                                          messages=len(result.chat_history),
                                          summary_sha256=sha256(result.summary.encode()).hexdigest())), flush=True)


if __name__ == "__main__":
    from probe import main
    main(dialogue)
