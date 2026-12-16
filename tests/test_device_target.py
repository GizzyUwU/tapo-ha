"""Test device target resolution for services."""
from unittest.mock import MagicMock, patch
from homeassistant.core import HomeAssistant, ServiceCall
from custom_components.tapo_cloud.services import _device_id_from_call


def test_device_id_from_ha_device_target():
    """Test resolving Tapo device ID from HA device registry target."""
    hass = MagicMock(spec=HomeAssistant)
    
    # Mock device registry
    mock_device_entry = MagicMock()
    mock_device_entry.identifiers = {("tapo_cloud", "803C3E996CA57D04861778F31F955A1424E5C8BA")}
    
    with patch("custom_components.tapo_cloud.services.dr.async_get") as mock_dev_reg:
        mock_dev_registry = MagicMock()
        mock_dev_registry.async_get.return_value = mock_device_entry
        mock_dev_reg.return_value = mock_dev_registry
        
        # Call with HA device_id in target
        call = MagicMock(spec=ServiceCall)
        call.data = {}  # No explicit device_id in data
        call.target = {"device_id": "abc123"}  # HA device registry ID
        
        result = _device_id_from_call(hass, call)
        
        assert result == "803C3E996CA57D04861778F31F955A1424E5C8BA"
        mock_dev_registry.async_get.assert_called_once_with("abc123")


def test_device_id_from_multiple_ha_devices():
    """Test resolving when multiple device IDs are provided."""
    hass = MagicMock(spec=HomeAssistant)
    
    # Mock device registry - first device has Tapo identifier
    mock_device_entry1 = MagicMock()
    mock_device_entry1.identifiers = {("tapo_cloud", "DEVICE1_HASH")}
    
    with patch("custom_components.tapo_cloud.services.dr.async_get") as mock_dev_reg:
        mock_dev_registry = MagicMock()
        mock_dev_registry.async_get.return_value = mock_device_entry1
        mock_dev_reg.return_value = mock_dev_registry
        
        call = MagicMock(spec=ServiceCall)
        call.data = {}
        call.target = {"device_id": ["ha_dev1", "ha_dev2"]}  # List of HA device IDs
        
        result = _device_id_from_call(hass, call)
        
        assert result == "DEVICE1_HASH"


def test_explicit_data_device_id_takes_precedence():
    """Test that data.device_id takes precedence over target."""
    hass = MagicMock(spec=HomeAssistant)
    
    call = MagicMock(spec=ServiceCall)
    call.data = {"device_id": "EXPLICIT_TAPO_ID"}
    call.target = {"device_id": "ha_device_id"}
    
    result = _device_id_from_call(hass, call)
    
    assert result == "EXPLICIT_TAPO_ID"


def test_device_id_from_entity_fallback():
    """Test fallback to entity resolution when no device target."""
    hass = MagicMock(spec=HomeAssistant)
    
    # Mock entity registry
    mock_entity_entry = MagicMock()
    mock_entity_entry.device_id = "ha_device_abc"
    mock_entity_entry.platform = "tapo_cloud"
    mock_entity_entry.unique_id = "803C3E996CA57D04861778F31F955A1424E5C8BA_detection"
    
    # Mock device registry
    mock_device_entry = MagicMock()
    mock_device_entry.identifiers = {("tapo_cloud", "803C3E996CA57D04861778F31F955A1424E5C8BA")}
    
    with patch("custom_components.tapo_cloud.services.er.async_get") as mock_ent_reg, \
         patch("custom_components.tapo_cloud.services.dr.async_get") as mock_dev_reg:
        
        mock_ent_registry = MagicMock()
        mock_ent_registry.async_get.return_value = mock_entity_entry
        mock_ent_reg.return_value = mock_ent_registry
        
        mock_dev_registry = MagicMock()
        mock_dev_registry.async_get.return_value = mock_device_entry
        mock_dev_reg.return_value = mock_dev_registry
        
        call = MagicMock(spec=ServiceCall)
        call.data = {}
        call.target = {"entity_id": "event.tapo_camera_detection"}
        
        result = _device_id_from_call(hass, call)
        
        assert result == "803C3E996CA57D04861778F31F955A1424E5C8BA"
