# File: tests/test_email_template_exporter.py
# Unit tests for Email Template Exporter module

import pytest
import pandas as pd
from datetime import date
from pathlib import Path
import tempfile

from reports.email_template_exporter import (
    BIEN_DONG_COLUMNS,
    TON_BAI_COLUMNS,
    BIEN_DONG_MAPPING,
    TON_BAI_MAPPING,
    get_operator_list,
    get_operator_codes,
    _create_empty_template,
    _map_to_template,
    filter_by_operator,
    export_bien_dong_for_operator,
    export_ton_bai_for_operator,
)
from config import Col


class TestTemplateColumns:
    """Test template column definitions"""
    
    def test_bien_dong_column_count(self):
        """BIEN DONG should have 49 columns"""
        assert len(BIEN_DONG_COLUMNS) == 49
    
    def test_ton_bai_column_count(self):
        """TON BAI should have 46 columns"""
        assert len(TON_BAI_COLUMNS) == 46
    
    def test_bien_dong_mapping_coverage(self):
        """BIEN DONG mapping should cover key columns"""
        assert len(BIEN_DONG_MAPPING) >= 20  # At least 20 mappings
    
    def test_ton_bai_mapping_coverage(self):
        """TON BAI mapping should cover key columns"""
        assert len(TON_BAI_MAPPING) >= 20  # At least 20 mappings


class TestOperatorFunctions:
    """Test operator helper functions"""
    
    def test_get_operator_list(self):
        """Should return list of operators"""
        operators = get_operator_list()
        assert isinstance(operators, list)
        assert len(operators) > 0
    
    def test_get_operator_codes(self):
        """Should return codes for a given operator"""
        # Get first operator from list
        operators = get_operator_list()
        if operators:
            codes = get_operator_codes(operators[0])
            assert isinstance(codes, list)


class TestCreateEmptyTemplate:
    """Test empty template creation"""
    
    def test_creates_dataframe_with_correct_columns(self):
        """Should create DataFrame with exact template columns"""
        df = _create_empty_template(BIEN_DONG_COLUMNS)
        assert list(df.columns) == BIEN_DONG_COLUMNS
        assert len(df) == 0


class TestMapToTemplate:
    """Test data mapping to template"""
    
    def test_map_with_data(self):
        """Should map data correctly"""
        # Create sample data
        data = {
            Col.CONTAINER: ['CONT001', 'CONT002'],
            Col.OPERATOR: ['VMC', 'VFC'],
            Col.FE: ['F', 'E'],
        }
        df = pd.DataFrame(data)
        
        # Map to template
        result = _map_to_template(df, BIEN_DONG_MAPPING, BIEN_DONG_COLUMNS)
        
        # Check columns
        assert list(result.columns) == BIEN_DONG_COLUMNS
        # Check data was mapped
        assert result['Số Container'].tolist() == ['CONT001', 'CONT002']
        assert result['F/E'].tolist() == ['F', 'E']
    
    def test_map_empty_dataframe(self):
        """Should return empty template for empty input"""
        df = pd.DataFrame()
        result = _map_to_template(df, BIEN_DONG_MAPPING, BIEN_DONG_COLUMNS)
        
        assert list(result.columns) == BIEN_DONG_COLUMNS
        assert len(result) == 0


class TestFilterByOperator:
    """Test operator filtering"""
    
    def test_filter_by_operator(self):
        """Should filter DataFrame by operator"""
        data = {
            Col.OPERATOR: ['VMC', 'VFC', 'VMC', 'VOSCO'],
            Col.CONTAINER: ['A', 'B', 'C', 'D'],
        }
        df = pd.DataFrame(data)
        
        result = filter_by_operator(df, 'VIMC Lines')
        assert result[Col.CONTAINER].tolist() == ['A', 'C']
    
    def test_filter_empty_dataframe(self):
        """Should handle empty DataFrame"""
        df = pd.DataFrame()
        result = filter_by_operator(df, 'VMC')
        assert len(result) == 0


class TestExportFunctions:
    """Test export functions"""
    
    def test_export_bien_dong_creates_file(self):
        """Export should create Excel file"""
        with tempfile.TemporaryDirectory() as tmpdir:
            # Create sample data
            data = {
                Col.CONTAINER: ['CONT001', 'CONT002'],
                Col.OPERATOR: ['VMC', 'VMC'],
                Col.FE: ['F', 'E'],
                Col.SOURCE_KEY: ['gate_in', 'gate_out'],
            }
            df = pd.DataFrame(data)
            
            # Export
            result = export_bien_dong_for_operator(
                df, 'VIMC Lines', 'N12.1.2026', Path(tmpdir)
            )
            
            assert result == Path(tmpdir) / 'BIEN DONG - VIMC Lines - N12.1.2026.xlsx'
            with pd.ExcelFile(result) as workbook:
                assert workbook.sheet_names == ['BIEN DONG']
            exported = pd.read_excel(result, sheet_name='BIEN DONG')
            assert exported['Số Container'].tolist() == ['CONT001', 'CONT002']
            assert exported['F/E'].tolist() == ['F', 'E']
    
    def test_export_ton_bai_creates_file(self):
        """Export TON BAI should create Excel file"""
        with tempfile.TemporaryDirectory() as tmpdir:
            # Create sample data
            data = {
                Col.CONTAINER: ['CONT001', 'CONT002'],
                Col.OPERATOR: ['VMC', 'VMC'],
                Col.FE: ['F', 'E'],
            }
            df = pd.DataFrame(data)
            
            # Export
            result = export_ton_bai_for_operator(
                df, 'VIMC Lines', 'N12.1.2026', Path(tmpdir)
            )
            
            assert result == Path(tmpdir) / 'TON BAI - VIMC Lines - N12.1.2026.xlsx'
            with pd.ExcelFile(result) as workbook:
                assert workbook.sheet_names == ['TON BAI']
            exported = pd.read_excel(result, sheet_name='TON BAI')
            assert exported['Container'].tolist() == ['CONT001', 'CONT002']
            assert exported['F/E'].tolist() == ['F', 'E']


def test_bulk_export_holds_conflict_across_stock_and_legacy_movements(tmp_path):
    from openpyxl import load_workbook
    from reports.email_template_exporter import export_all_operators

    movements = pd.DataFrame({
        Col.CONTAINER: ['MOVEMENT-A', 'DISPUTED'], Col.OPERATOR: ['VMC', 'VMC'],
        'NguonGoc': ['GATE IN', 'GATE IN'],
    })
    closing = pd.DataFrame({Col.CONTAINER: ['STOCK-B', 'DISPUTED'], Col.OPERATOR: ['VFC', 'VFC']})
    result = export_all_operators(movements, closing, 'N12.1.2026', tmp_path, parallel=False)

    assert set(result) == {'VIMC Lines', 'Vinafco'}
    assert result['VIMC Lines']['ton_bai'] is None
    assert result['Vinafco']['bien_dong'] is None
    for carrier, label, sheet, cid in (
        ('VIMC Lines', 'bien_dong', 'BIEN DONG', 'MOVEMENT-A'),
        ('Vinafco', 'ton_bai', 'TON BAI', 'STOCK-B'),
    ):
        path = result[carrier][label]
        assert path.name == f'{sheet} - {carrier} - N12.1.2026.xlsx'
        book = load_workbook(path, read_only=True)
        try:
            rows = list(book[sheet].values)
            container_column = rows[0].index('Số Container' if label == 'bien_dong' else 'Container')
            assert [row[container_column] for row in rows[1:]] == [cid]
        finally:
            book.close()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
