"""PDF -> editable HWPX (Hancom Office) conversion component.

Pipeline: pdf_reader measures a page, extract turns it into validated
blocks (schema), an optional ai backend may transcribe instead, reconcile
keeps measured styles, hwpx_writer writes the blocks and convert runs the
whole document. See README.md for the Hancom layout rules this relies on.

The public names load on first use (PEP 562). Importing a submodule such as
text_spacing therefore no longer pulls in numpy or http.client at startup.
Each import below is written literally so PyInstaller still finds it.
"""

__all__ = ['DEFAULT_MODEL', 'MODELS', 'ConversionError', 'GeminiClient', 'RelayClient', 'convert_document',
           'native_page', 'validate_page', 'verify_package', 'write_page']


def __getattr__(name):
    if name in ('DEFAULT_MODEL', 'MODELS', 'GeminiClient', 'RelayClient'):
        from .ai import DEFAULT_MODEL, MODELS, GeminiClient, RelayClient
        value = dict(DEFAULT_MODEL=DEFAULT_MODEL, MODELS=MODELS, GeminiClient=GeminiClient,
                     RelayClient=RelayClient)[name]
    elif name in ('convert_document', 'verify_package'):
        from .convert import convert_document, verify_package
        value = dict(convert_document=convert_document, verify_package=verify_package)[name]
    elif name == 'native_page':
        from .extract import native_page as value
    elif name == 'write_page':
        from .hwpx_writer import write_page as value
    elif name in ('ConversionError', 'validate_page'):
        from .schema import ConversionError, validate_page
        value = dict(ConversionError=ConversionError, validate_page=validate_page)[name]
    else:
        raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
