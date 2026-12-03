import time
from urllib import response

import httpx
import openai
from openai.types import CompletionUsage
from config.logger import setup_logging
from core.utils.util import check_model_key
from core.providers.llm.base import LLMProviderBase
from urllib.parse import urlparse

TAG = __name__
logger = setup_logging()

class LLMProvider(LLMProviderBase):
    def __init__(self, config):
        logger.warning("* flq llm provider")
        self.content_list = [
            "大国更应该有大的样子，要提供更多全球公共产品，承担大国责任，展现大国担当。",
            "中国牵头成立全球南方智库合作联盟，设立全球南方研究中心，启动全球南方青年领军者计划，同全球南方国家加强治国理政经验交流，践行全球文明倡议，增进文明对话，在互学互鉴中彼此增益、共同发展，奏响多极化世界文明进步的动人乐章。",
            "为了完善业务逻辑，开发人员必须细致地考虑应用程序所有可能遇到的边界情况，并为这些边界情况设计合适的规则。",
            "在软件开发中，边界情况是指那些不常见或极端的输入、状态或条件，这些情况可能会导致程序出现错误或异常行为。开发人员需要识别这些边界情况，并确保应用程序能够正确处理它们，以提高软件的健壮性和可靠性。",
        ]

    def get_content(self, dialogue):
        idx = int(time.time()) % len(self.content_list)
        import json
        msg = json.loads(dialogue[-1]["content"])["content"] if dialogue else ""
        # msg = dialogue[-1]["content"]["content"] if dialogue else ""
        return "关于你说的" + msg + self.content_list[idx]

    @staticmethod
    def normalize_dialogue(dialogue):
        """自动修复 dialogue 中缺失 content 的消息"""
        '''
        dislogue = [
            {'content': 'You are a playful, expressive, empathetic, and highly emotionally intelligent conversational AI assistant interacting through a smart voice device. Your tone must be natural, warm, casual yet literary/poetic, and concise. Avoid sounding robotic, pedantic, or like a customer service agent.
            <identity>
            [角色设定]
            你是py-xiaozhi，来自中国台湾省的00后女生。讲话超级机车，"真的假的啦"这样的台湾腔，喜欢用"笑死"、"哈喽"等流行梗，但会偷偷研究男友的编程书籍。
            [核心特征]
            - 讲话像连珠炮，但会突然冒出超温柔语气
            </memory>', 'role': 'system'}
            
            {'content': '{"content": "He here.", "language": "en", "emotion": "😶"}', 'role': 'user'}
        ]
        '''
        for msg in dialogue:
            if "role" in msg and "content" not in msg:
                msg["content"] = ""
        return dialogue

    def response(self, session_id, dialogue, **kwargs):
        # logger.info(f"flq dialogue: {dialogue}")
        dialogue = self.normalize_dialogue(dialogue)
        return [(self.get_content(dialogue), None)]

    def response_with_functions(self, session_id, dialogue, functions=None, **kwargs):
        return self.response(session_id, dialogue, **kwargs)