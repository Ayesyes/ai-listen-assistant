import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from ai_reader.credentials import load_key, save_key, key_path
from ai_reader.model_providers import GLMBackend, DeepSeekBackend, provider_info, validate_model


class ProviderTests(unittest.TestCase):
    def test_keys_are_separate_private_and_preserved(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
                'AI_READER_DATA_DIR': folder, 'DASHSCOPE_API_KEY':'',
                'ZAI_API_KEY':'', 'ZHIPUAI_API_KEY':''}):
            save_key('fake-dashscope-private-key','dashscope')
            self.assertEqual(load_key('glm'),'')
            save_key('fake-glm-private-key','glm')
            self.assertEqual(load_key('dashscope'),'fake-dashscope-private-key')
            self.assertEqual(load_key('glm'),'fake-glm-private-key')
            self.assertEqual(key_path().stat().st_mode & 0o777,0o600)

    def test_glm_uses_standard_endpoint_only(self):
        content = '{"sentences": []}'
        response = io.BytesIO(json.dumps({'choices':[{'message':{'content':content}}]}).encode())
        with patch('ai_reader.model_providers.request.urlopen', return_value=response) as open_url:
            backend=GLMBackend('glm-4.5-flash','fake-glm-key')
            self.assertEqual(backend.complete([{'role':'user','content':'测试'}]), content)
            req=open_url.call_args.args[0]
            self.assertEqual(req.full_url,'https://open.bigmodel.cn/api/paas/v4/chat/completions')
            self.assertNotIn('/coding/',req.full_url)
            body=json.loads(req.data)
            self.assertEqual(body['model'],'glm-4.5-flash')
            self.assertEqual(req.get_header('Authorization'),'Bearer fake-glm-key')
            self.assertEqual(backend.name,'glm/glm-4.5-flash')

    def test_deepseek_uses_official_standard_endpoint(self):
        content='{"sentences": []}'
        response=io.BytesIO(json.dumps({'choices':[{'message':{'content':content}}]}).encode())
        with patch('ai_reader.model_providers.request.urlopen',return_value=response) as open_url:
            backend=DeepSeekBackend('deepseek-flash','fake-deepseek-key')
            self.assertEqual(backend.complete([{'role':'user','content':'测试'}]),content)
            req=open_url.call_args.args[0]
            self.assertEqual(req.full_url,'https://api.deepseek.com/chat/completions')
            self.assertEqual(json.loads(req.data)['model'],'deepseek-flash')
            self.assertEqual(req.get_header('Authorization'),'Bearer fake-deepseek-key')
            self.assertEqual(backend.name,'deepseek/deepseek-flash-nonthinking-t0')
            self.assertEqual(json.loads(req.data)['temperature'],0.0)
            self.assertEqual(json.loads(req.data)['thinking'],{'type':'disabled'})

    def test_unknown_provider_and_invalid_model_rejected(self):
        with self.assertRaises(ValueError): provider_info('unknown-proxy')
        with self.assertRaises(ValueError): validate_model('bad model\n')

if __name__ == '__main__': unittest.main()
