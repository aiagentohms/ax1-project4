"""연습 대본 시험용 Transformers 자식 프로세스. 로컬 safetensors만 사용한다."""
from contextlib import redirect_stdout
import json
from pathlib import Path
import sys
from time import perf_counter_ns


def main(root: Path) -> None:
    # https://huggingface.co/docs/transformers/en/installation#offline-mode
    # https://huggingface.co/docs/transformers/en/chat_templating
    request = json.load(sys.stdin)
    with redirect_stdout(sys.stderr):
        import torch
        import transformers
        from transformers import AutoModelForCausalLM, AutoTokenizer, GenerationConfig

        if not torch.cuda.is_available() or not torch.cuda.is_bf16_supported():
            raise RuntimeError("cuda_bf16_unavailable")
        start = perf_counter_ns()
        tokenizer = AutoTokenizer.from_pretrained(root, local_files_only=True, trust_remote_code=False)
        model = AutoModelForCausalLM.from_pretrained(root, local_files_only=True, trust_remote_code=False,
                                                    use_safetensors=True, dtype=torch.bfloat16,
                                                    attn_implementation="sdpa").to("cuda").eval()
        torch.cuda.synchronize()
        load_ms = (perf_counter_ns() - start) // 1_000_000
        messages = request["messages"]
        messages[0]["content"] += "\n\n출력 JSON 스키마:\n" + json.dumps(request["schema"], ensure_ascii=False,
                                                                       separators=(",", ":"), sort_keys=True)
        templating = {"enable_thinking": False} if "enable_thinking" in str(tokenizer.chat_template) else {}
        inputs = tokenizer.apply_chat_template(messages, tokenize=True, add_generation_prompt=True,
                                               return_dict=True, return_tensors="pt", **templating).to("cuda")
        input_tokens = inputs["input_ids"].shape[-1]
        if input_tokens + request["output_tokens"] > request["context_tokens"]:
            raise RuntimeError("input_exceeds_context")
        eos = model.generation_config.eos_token_id or tokenizer.eos_token_id
        pad = tokenizer.pad_token_id if tokenizer.pad_token_id is not None else tokenizer.eos_token_id
        settings = GenerationConfig(do_sample=False, max_new_tokens=request["output_tokens"], eos_token_id=eos, pad_token_id=pad)
        start = perf_counter_ns()
        with torch.inference_mode():
            generated = model.generate(**inputs, generation_config=settings)
        torch.cuda.synchronize()
        generation_ms = (perf_counter_ns() - start) // 1_000_000
        suffix = generated[0, input_tokens:].tolist()
        eos_values = set(eos if isinstance(eos, list) else [eos])
        cut_off = len(suffix) >= request["output_tokens"] and suffix[-1] not in eos_values
    print(json.dumps({"content": tokenizer.decode(suffix, skip_special_tokens=True), "input_tokens": input_tokens,
                      "output_tokens": len(suffix), "load_ms": load_ms, "generation_ms": generation_ms,
                      "cuda_dtype": str(model.dtype), "transformers": transformers.__version__,
                      "cut_off": cut_off}, ensure_ascii=False))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
