"""LLM服务模块"""

import logging

from hello_agents import HelloAgentsLLM
from ..config import get_settings


logger = logging.getLogger(__name__)

# 全局LLM实例
_llm_instance = None


def get_llm() -> HelloAgentsLLM:
    """
    获取LLM实例(单例模式)
    
    Returns:
        HelloAgentsLLM实例
    """
    global _llm_instance
    
    if _llm_instance is None:
        settings = get_settings()

        # Settings reads backend/.env directly, but pydantic-settings does not
        # export those values back to os.environ. Pass the resolved values
        # explicitly instead of relying on HelloAgentsLLM to read process env.
        _llm_instance = HelloAgentsLLM(
            model=settings.llm_model_id or settings.openai_model,
            api_key=settings.llm_api_key or settings.openai_api_key,
            base_url=settings.llm_base_url or settings.openai_base_url,
            timeout=settings.llm_timeout,
        )
        
        logger.info(
            "LLM service initialized: provider=%s model=%s",
            _llm_instance.provider,
            _llm_instance.model,
        )
    
    return _llm_instance


def reset_llm():
    """重置LLM实例(用于测试或重新配置)"""
    global _llm_instance
    _llm_instance = None

