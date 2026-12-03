import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from rag_service.app import create_app
from rag_service.config import Settings
from rag_service.generated_answers import generate_answer


class Model:
    def __init__(self, result): self.result, self.calls = result, 0
    def complete(self, messages):
        self.calls += 1
        return {'content': json.dumps(self.result, ensure_ascii=False)}


class Embedding:
    def profile(self): return {'mode':'test','model':'fixed','fingerprint':'generated'}
    def matches(self, p): return p == self.profile()
    def embed(self, texts): return [[1., .5] for _ in texts]


class GeneratedAnswerTests(unittest.TestCase):
    def setUp(self):
        self.hit = {'id':'k1','text':'润滑不足会加速磨损。应检查润滑油，必要时更换。',
                    'source':{'document_id':'d1','document_revision':1,'title':'资料.md','sha256':'hash','locator':'第1段','original_quote':'润滑不足会加速磨损。应检查润滑油，必要时更换。'}}

    def result(self):
        return {'paragraphs':[{'text':'从资料来看，应把润滑检查作为排查重点，发现问题后及时处理。',
                               'citations':[{'knowledge_id':'k1','quote':'润滑不足会加速磨损。应检查润滑油，必要时更换。'}]}]}

    def test_synthesis_always_calls_model_and_keeps_literal_sources(self):
        model = Model(self.result())
        result = generate_answer('润滑不足应该如何处理？',[self.hit],lambda:model)
        self.assertEqual(model.calls,1)
        self.assertEqual(result['mode'],'grounded_generation')
        self.assertIn('排查重点',result['answer']); self.assertIn('[1]',result['answer'])
        self.assertEqual(result['citations'][0]['source'],self.hit['source'])
        self.assertIn(result['citations'][0]['quote'],self.hit['text'])

    def test_bad_citation_or_unreferenced_paragraph_is_rejected(self):
        for citations in ([],[{'knowledge_id':'invented','quote':'润滑不足'}],[{'knowledge_id':'k1','quote':'不在原文中的内容'}]):
            result=self.result(); result['paragraphs'][0]['citations']=citations
            with self.subTest(citations=citations), self.assertRaisesRegex(ValueError,'引用校验'):
                generate_answer('问题',[self.hit],lambda:Model(result))

    def test_chat_repairs_layout_and_preserves_original_quote(self):
        hit = {**self.hit, 'text': '应检查润滑\n油，必要时更换。'}
        paragraph = {'text': '应检查润滑情况。 [7]', 'citations': [
            {'knowledge_id': 'k1', 'quote': '应检查润滑油， 必要时更换。'}]}
        model = Model({'paragraphs': [paragraph]})
        result = generate_answer('怎么处理？', [hit], lambda: model, repair=True)
        self.assertEqual(model.calls, 1)
        self.assertEqual(result['answer'], '应检查润滑情况。 [1]')
        self.assertEqual(result['citations'][0]['quote'], hit['text'])

    def test_chat_rejects_changed_thresholds_even_after_repair(self):
        hit = {**self.hit, 'text': '阈值 ≥ 1.2 mm/s。'}
        for quote in ('阈值 > 1.2 mm/s。', '阈值 ≥ 12 mm/s。', '阈值 ≥ 1.2 m/s。'):
            with self.subTest(quote=quote):
                model = Model({'paragraphs': [{'text': quote, 'citations': [
                    {'knowledge_id': 'k1', 'quote': quote}]}]})
                with self.assertRaisesRegex(ValueError, '引文与本轮证据原文不匹配'):
                    generate_answer('阈值是多少？', [hit], lambda: model, repair=True)
                self.assertEqual(model.calls, 2)

    def test_analysis_review_can_complete_comparison_using_current_evidence(self):
        question = '事后维修与预测性维护在时机和成本上有什么区别？'
        hit = dict(self.hit, text='事后维修在故障后抢修。预测性维护在预警后安排检修，可降低紧急抢修成本。')
        draft = {'paragraphs': [{'text': '预测性维护在预警后安排检修。',
                                 'citations': [{'knowledge_id': 'k1', 'quote': '预测性维护在预警后安排检修'}]}]}
        reviewed = {'paragraphs': [{'text': '事后维修发生在故障之后。预测性维护在预警后安排检修，可降低紧急抢修成本。',
                                    'citations': [{'knowledge_id': 'k1', 'quote': hit['text']}]}]}
        with patch.object(Model, 'complete', side_effect=[
            {'content': json.dumps(draft)}, {'content': json.dumps(reviewed)},
        ]) as complete:
            result = generate_answer(question, [hit], lambda: Model(None), repair=True)
        self.assertIn('事后维修发生在故障之后', result['answer'])
        self.assertEqual(result['citations'][0]['quote'], hit['text'])
        self.assertEqual(complete.call_count, 2)
        review = json.loads(complete.call_args.args[0][-1]['content'])
        self.assertEqual(review['question'], question)
        self.assertEqual(review['evidence'][0]['text'], hit['text'])
        self.assertIn('预测性维护在预警后安排检修', review['draft_answer'])

    def test_unusable_review_keeps_valid_initial_answer(self):
        changed = self.result()
        changed['paragraphs'][0]['citations'][0]['quote'] = '资料中没有这句话'
        for revision in ({'content': json.dumps(changed)}, {'content': '{'},
                         {'content': '{"paragraphs": null}'}, TimeoutError()):
            with self.subTest(revision=revision), patch.object(Model, 'complete', side_effect=[
                {'content': json.dumps(self.result())}, revision,
            ]) as complete:
                result = generate_answer('为什么需要检查润滑？', [self.hit], lambda: Model(None), repair=True)
                self.assertEqual(result['status'], 'answered')
                self.assertIn('排查重点', result['answer'])
                self.assertEqual(complete.call_count, 2)

    def test_multiple_choice_with_analysis_words_skips_extra_review(self):
        model = Model(self.result())
        question = '下列哪个是磨损的原因？\nA. 润滑不足\nB. 润滑充分'
        result = generate_answer(question, [self.hit], lambda: model)
        self.assertEqual(result['status'], 'answered')
        self.assertEqual(model.calls, 1)

    def test_no_evidence_skips_model_and_model_can_report_insufficient(self):
        def unexpected(): self.fail('空依据不应调用模型')
        self.assertEqual(generate_answer('问题',[],unexpected)['status'],'insufficient_evidence')
        self.assertEqual(generate_answer('问题',[self.hit],lambda:Model({'paragraphs':[]}))['status'],'insufficient_evidence')

    def test_prompt_clipping_cannot_be_bypassed_by_quote_from_unseen_tail(self):
        hit={**self.hit,'text':'前文'*4000+'不在传入证据里的尾部'}
        result=self.result(); result['paragraphs'][0]['citations']=[{'knowledge_id':'k1','quote':'不在传入证据里的尾部'}]
        with self.assertRaises(ValueError): generate_answer('问题',[hit],lambda:Model(result))

    def test_generated_endpoint_keeps_release_auth_and_old_answer_contract(self):
        with tempfile.TemporaryDirectory() as root:
            model=Model(self.result())
            app=create_app(Settings(Path(root),'admin-token-123','read-token-123'),embedder=Embedding(),answer_model_factory=lambda:model)
            store=app.state.store; kb=store.create_kb('综合回答')['id']
            up=store.reserve_upload(kb,'资料.md',b'source')
            doc=store.finish_upload(up['document_id'],1,{'rules':[],'warnings':[],'blocks':[{'id':'b1','kind':'description','text':self.hit['text'],'locator':'第1段'}]})
            store.review(doc['id'],doc['edit_version'],'description','approved'); release=store.publish(kb,Embedding())
            model.result['paragraphs'][0]['citations'][0]['knowledge_id']=release['entries'][0]['id']
            with TestClient(app) as c:
                body={'kb_id':kb,'release_id':release['id'],'query':'润滑不足应该如何处理？'}
                self.assertEqual(c.post('/api/v1/generated-answers',json=body).status_code,401)
                c.headers['Authorization']='Bearer read-token-123'
                response=c.post('/api/v1/generated-answers',json=body)
                self.assertEqual(response.status_code,200,response.text)
                self.assertEqual(response.json()['release_id'],release['id'])
                self.assertEqual(response.json()['mode'],'grounded_generation')
                self.assertEqual(c.post('/api/v1/generated-answers',json={**body,'release_id':'missing'}).status_code,404)
                self.assertEqual(c.post('/api/v1/generated-answers',json={**body,'extra':True}).status_code,422)


if __name__=='__main__': unittest.main()
