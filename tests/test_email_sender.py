# File: tests/test_email_sender.py
# V5.3: Tests cho email sender module

import pytest
from pathlib import Path
from unittest.mock import patch
import pandas as pd
import sys
import os

# Add parent dir to path for imports
parent_dir = Path(__file__).parent.parent
sys.path.insert(0, str(parent_dir))
os.chdir(parent_dir)  # Change to project root


class TestEmailTemplate:
    """Tests cho email template generation."""
    
    def test_default_template_generation(self):
        """Test tạo email template mặc định."""
        from reports.email_sender import get_email_template
        
        html = get_email_template(
            operator_name="Test Operator",
            date_str="N12.1.2026",
            bien_dong_count=100,
            ton_bai_count=500,
            template_type="default"
        )
        
        assert "Test Operator" in html
        assert "N12.1.2026" in html
        assert "100" in html
        assert "500" in html
        assert "<!DOCTYPE html>" in html
    
    def test_vimc_template_generation(self):
        """Test tạo email template cho VIMC."""
        from reports.email_sender import get_email_template
        
        html = get_email_template(
            operator_name="VIMC Lines",
            date_str="N12.1.2026",
            bien_dong_count=50,
            ton_bai_count=200,
            template_type="vimc"
        )
        
        assert "VIMC Lines" in html
        assert "Cảng Tiên Sa" in html  # VIMC template has this
        assert "50" in html
        assert "200" in html


class TestOperatorEmailConfig:
    """Tests cho operator email configuration."""
    
    def test_default_config_exists(self):
        """Test config mặc định tồn tại."""
        from reports.email_sender import OPERATOR_EMAIL_CONFIG
        
        assert "VIMC Lines" in OPERATOR_EMAIL_CONFIG
        assert "Vinafco" in OPERATOR_EMAIL_CONFIG
        assert "Vosco" in OPERATOR_EMAIL_CONFIG
    
    def test_config_structure(self):
        """Test cấu trúc config."""
        from reports.email_sender import OPERATOR_EMAIL_CONFIG
        
        for operator, config in OPERATOR_EMAIL_CONFIG.items():
            assert "recipients" in config
            assert "enabled" in config
            assert isinstance(config["recipients"], list)
            assert isinstance(config["enabled"], bool)
    
    def test_update_config(self):
        """Test cập nhật config."""
        from reports.email_sender import update_operator_email_config, OPERATOR_EMAIL_CONFIG
        
        original_recipients = OPERATOR_EMAIL_CONFIG["VIMC Lines"]["recipients"].copy()
        
        # Update
        update_operator_email_config({
            "VIMC Lines": {"recipients": ["test@example.com"]}
        })
        
        assert "test@example.com" in OPERATOR_EMAIL_CONFIG["VIMC Lines"]["recipients"]
        
        # Restore
        update_operator_email_config({
            "VIMC Lines": {"recipients": original_recipients}
        })


class TestOperatorEmailSender:
    """Tests cho OperatorEmailSender class."""
    
    def test_init(self):
        """Test khởi tạo sender."""
        from reports.email_sender import OperatorEmailSender
        
        sender = OperatorEmailSender(
            smtp_server="smtp.test.com",
            smtp_port=587,
            sender_email="test@test.com",
            sender_password="password"
        )
        
        assert sender.smtp_server == "smtp.test.com"
        assert sender.smtp_port == 587
        assert sender.sender_email == "test@test.com"
    
    def test_send_without_credentials_fails(self):
        """Test gửi không có credentials phải fail."""
        from reports.email_sender import OperatorEmailSender
        
        sender = OperatorEmailSender()  # No credentials
        
        result = sender.send_to_operator(
            operator_name="VIMC Lines",
            date_str="N12.1.2026"
        )
        
        assert result["success"] == False
        assert "email gửi" in result["message"].lower() or "credentials" in result["message"].lower()
    
    def test_send_without_attachments_fails(self):
        """Test gửi không có file đính kèm phải fail."""
        from reports.email_sender import OperatorEmailSender
        
        sender = OperatorEmailSender(
            sender_email="test@test.com",
            sender_password="password"
        )
        
        result = sender.send_to_operator(
            operator_name="VIMC Lines",
            date_str="N12.1.2026",
            bien_dong_file=None,
            ton_bai_file=None
        )
        
        assert result["success"] == False
        assert "file" in result["message"].lower()
    
    @patch('smtplib.SMTP')
    def test_send_success(self, mock_smtp, tmp_path, monkeypatch):
        from email import message_from_string
        from config import Col
        from reports.email_sender import OPERATOR_EMAIL_CONFIG, OperatorEmailSender
        from reports.email_template_exporter import export_ton_bai_for_operator

        date_str = 'N12.1.2026'
        operator = 'VIMC Lines'
        monkeypatch.setitem(OPERATOR_EMAIL_CONFIG, operator, {
            'recipients': ['recipient@example.com'], 'enabled': True,
        })
        stock = pd.DataFrame({Col.CONTAINER: ['SYNTHETIC'], Col.OPERATOR: [' svm ']})
        path = export_ton_bai_for_operator(stock, operator, date_str, tmp_path)
        sender = OperatorEmailSender(sender_email='sender@example.com', sender_password='synthetic')
        result = sender.send_to_operator(operator, date_str, ton_bai_file=path)

        assert not result['success'] and 'B14' in result['message']
        mock_smtp.assert_not_called()
        from openpyxl import load_workbook
        from openpyxl.packaging.custom import StringProperty
        book = load_workbook(path)
        for key, value in {'Carrier': operator, 'StockBasis': 'B14_APPROVED', 'ApprovalDigest': 'a' * 64}.items():
            book.custom_doc_props.append(StringProperty(name=key, value=value))
        book.save(path)
        book.close()
        result = sender.send_to_operator(operator, date_str, ton_bai_file=path)
        assert result['success']
        mock_smtp.assert_called_once()
        smtp = mock_smtp.return_value
        smtp.sendmail.assert_called_once()
        _, recipients, message = smtp.sendmail.call_args.args
        assert recipients == ['recipient@example.com']
        attachments = [part.get_filename() for part in message_from_string(message).walk() if part.get_filename()]
        assert attachments == [path.name]

    @patch('smtplib.SMTP')
    def test_wrong_carrier_attachment_is_rejected_before_connection(self, mock_smtp, tmp_path, monkeypatch):
        from reports.email_sender import OPERATOR_EMAIL_CONFIG, OperatorEmailSender

        date_str = 'N12.1.2026'
        operator = 'VIMC Lines'
        monkeypatch.setitem(OPERATOR_EMAIL_CONFIG, operator, {
            'recipients': ['recipient@example.com'], 'enabled': True,
        })
        path = tmp_path / f'TON BAI - {operator} - {date_str}.xlsx'
        pd.DataFrame({'Container': ['SYNTHETIC'], 'Hãng khai thác': ['VFC']}).to_excel(
            path, sheet_name='TON BAI', index=False
        )
        sender = OperatorEmailSender(sender_email='sender@example.com', sender_password='synthetic')
        result = sender.send_to_all_operators({operator: {'ton_bai': path}}, date_str)

        assert not result[operator]['success']
        assert 'xác minh' in result[operator]['message']
        mock_smtp.assert_not_called()


class TestParallelExport:
    """Tests cho parallel export functionality."""
    
    def test_export_all_operators_parallel(self):
        """Test export với parallel processing."""
        from reports.email_template_exporter import export_all_operators
        import tempfile
        
        # Create test data
        df_bien_dong = pd.DataFrame({
            'Số Container': ['CONT001', 'CONT002'],
            'Hãng khai thác': ['VMC', 'VFC']
        })
        
        df_ton_bai = pd.DataFrame({
            'Số Container': ['CONT001', 'CONT002', 'CONT003'],
            'Hãng khai thác': ['VMC', 'VFC', 'VOC']
        })
        
        with tempfile.TemporaryDirectory() as tmpdir:
            results = export_all_operators(
                df_bien_dong=df_bien_dong,
                df_ton_bai=df_ton_bai,
                date_str="N12.1.2026",
                output_dir=Path(tmpdir),
                operators=["VIMC Lines", "Vinafco"],
                parallel=True  # Test parallel
            )
            
            assert set(results) == {'VIMC Lines'}
            for carrier, expected in [('VIMC Lines', ['CONT001'])]:
                path = results[carrier]['ton_bai']
                assert path.name == f'TON BAI - {carrier} - N12.1.2026.xlsx'
                with pd.ExcelFile(path) as workbook:
                    assert workbook.sheet_names == ['TON BAI']
                assert pd.read_excel(path, sheet_name='TON BAI')['Container'].tolist() == expected


if __name__ == '__main__':
    pytest.main([__file__, '-v'])
