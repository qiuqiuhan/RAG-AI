"""DeepSeek（或任意 OpenAI 兼容端点）连通性测试脚本 —— LangChain 版。

用法：python test_deepseek.py
走全项目统一的 LangChain 运行时 `src.langchain_llm`（ChatOpenAI），
模型档案 / extra_body / 端点配置与主程序完全一致。
"""

from openai import (
    APIConnectionError,
    APIStatusError,
    AuthenticationError,
    RateLimitError,
)

from src import langchain_llm
from src.config import LLM_API_KEY, LLM_BASE_URL, LLM_MODEL, LLM_PROVIDER


def test_deepseek():
    print("\n========== DeepSeek API 测试（LangChain ChatOpenAI） ==========\n")

    # 1. 检查配置
    print("服务商：", LLM_PROVIDER)
    print("模型：", LLM_MODEL)
    print("API 地址：", LLM_BASE_URL)
    print("密钥已读取：", bool(LLM_API_KEY))

    if not LLM_API_KEY:
        print("失败：没有读取到 API Key")
        return

    try:
        # 2. 构造 LangChain 聊天模型
        model = langchain_llm.build_chat_model(
            timeout=60.0,
            retries=2,
            extra_body={"thinking": {"type": "disabled"}},
        )

        # 3. 发送测试请求（Runnable.invoke，返回 AIMessage）
        print("\n正在连接 DeepSeek...")
        message = model.invoke(
            langchain_llm.to_lc_messages(
                [
                    {"role": "system", "content": "你是一个专业的中文 AI 助手。"},
                    {"role": "user", "content": "请用三句话介绍什么是 RAG 技术。"},
                ]
            )
        )

        # 4. 获取结果
        print("\n========== AI 回答 ==========\n")
        print(langchain_llm.message_text(message))

        print("\n========== Token 使用情况 ==========\n")
        print(getattr(message, "usage_metadata", None) or "（端点未返回 usage）")

        print("\nDeepSeek API 连接成功！")

    except AuthenticationError:
        print("认证失败：请检查 API Key 是否正确或已被撤销。")

    except RateLimitError as e:
        print("请求频率或额度限制：", e)

    except APIConnectionError as e:
        print("网络连接失败：", e)

    except APIStatusError as e:
        print("API 返回错误状态：", e.status_code)
        print("错误详情：", e.message)

    except Exception as e:
        print("其他错误：", type(e).__name__, str(e))


if __name__ == "__main__":
    test_deepseek()