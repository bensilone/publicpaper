from publicpapers.app import create_app
from publicpapers.config import get_settings

app = create_app(get_settings())
