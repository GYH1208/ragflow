import json
from unittest import TestCase
from unittest.mock import Mock, patch

from deepdoc.parser.paddleocr_parser import PaddleOCRConfig, PaddleOCRParser


class TestPaddleOCRParser(TestCase):
    def test_vl_18_job(self):
        parser = PaddleOCRParser(base_url="https://ocr.example", algorithm="PaddleOCR-VL-1.8", access_token="test")
        submitted = Mock(status_code=200)
        submitted.json.return_value = {"data": {"jobId": "test-job"}}
        done = Mock(status_code=200)
        done.json.return_value = {"data": {"state": "done", "resultUrl": {"jsonUrl": "https://ocr.example/result"}}}
        page = {"prunedResult": {"parsing_res_list": [{"block_content": "识别成功"}]}}
        result = Mock(text=json.dumps({"result": {"layoutParsingResults": [page]}}))

        with patch("requests.post", return_value=submitted) as post, patch("requests.get", side_effect=[done, result]):
            text = parser.parse_image("test.png", binary=b"image", algorithm_config={"use_layout_detection": True})

        self.assertEqual(post.call_args.args[0], "https://ocr.example/api/v2/ocr/jobs")
        form = post.call_args.kwargs["data"]
        self.assertEqual(form["model"], "PaddleOCR-VL-1.8")
        self.assertTrue(json.loads(form["optionalPayload"])["useLayoutDetection"])
        self.assertEqual(text, "识别成功")

    def test_legacy_and_unknown_algorithms(self):
        for algorithm in ("PaddleOCR-VL-1.6", "PaddleOCR-VL-1.5", "PaddleOCR-VL", "PP-OCRv6", "PP-OCRv5", "PP-StructureV3"):
            with self.subTest(algorithm=algorithm):
                self.assertEqual(PaddleOCRConfig.from_dict({"algorithm": algorithm}).algorithm, algorithm)
        with self.assertRaisesRegex(ValueError, "Unsupported algorithm"):
            PaddleOCRConfig.from_dict({"algorithm": "unknown"})
