"""One OpenAI-compatible teacher endpoint. Credentials remain local."""

import json
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


class TeacherAPI:
    def __init__(self, config):
        self.config = json.loads(Path(config).read_text())
        self.model = self.config["model"]
        self.url = self.config["base_url"].rstrip("/") + "/chat/completions"

    def complete(self, messages, tools, max_tokens=2048, timeout=90):
        body = dict(self.config.get("extra", {}), model=self.model, messages=messages,
                    tools=tools, max_tokens=max_tokens, stream=False)
        if self.config.get("capture_tokens"):
            body.update(logprobs=True, top_logprobs=20, return_token_ids=True, return_tokens_as_token_ids=True)
        request = Request(self.url, json.dumps(body).encode(),
                          {"Authorization": "Bearer " + self.config["api_key"],
                           "Content-Type": "application/json"})
        started = time.monotonic()
        try:
            with urlopen(request, timeout=timeout) as response:
                data = json.load(response)
        except HTTPError as error:
            raise RuntimeError(f"Teacher HTTP {error.code}") from None
        choice = data["choices"][0]
        message = choice["message"]
        history = {key: message[key] for key in
                   ("role", "content", "tool_calls", "reasoning_content")
                   if key in message and message[key] is not None}
        history["role"] = "assistant"
        assistant = {"role": "assistant", "content": message.get("content") or ""}
        if message.get("tool_calls"):
            assistant["tool_calls"] = [
                {"id": call["id"], "type": "function",
                 "function": {"name": call["function"]["name"],
                              "arguments": json.loads(call["function"]["arguments"])}}
                for call in message["tool_calls"]
            ]
        metadata = {"response_id": data.get("id"), "model": data.get("model", self.model),
                    "finish_reason": choice.get("finish_reason"), "usage": data.get("usage", {}),
                    "seconds": time.monotonic() - started}
        if self.config.get("capture_tokens"):
            prompt = data["prompt_token_ids"]
            tokens = choice["token_ids"]
            scores = choice["logprobs"]["content"]
            if len(scores) != len(tokens):
                raise ValueError("Incomplete student token probabilities")
            positions = []
            for i, (token, score) in enumerate(zip(tokens, scores)):
                if score["token"] != f"token_id:{token}":
                    raise ValueError("Student token identity differs")
                candidates = {token: float(score["logprob"])}
                for item in score["top_logprobs"]:
                    candidates[int(item["token"].removeprefix("token_id:"))] = float(item["logprob"])
                positions.append({"position": len(prompt)+i, "token_ids": list(candidates),
                                  "logprobs": list(candidates.values())})
            metadata["sampling"] = {"input_ids": prompt+tokens, "prompt_length": len(prompt),
                                    "student_top_logprobs": positions,
                                    "policy_sha": self.config["policy_sha"],
                                    "student_template_sha": self.config["student_template_sha"]}
        return assistant, history, metadata
