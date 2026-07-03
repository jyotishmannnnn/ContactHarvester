"""ContactHarvester — free, open-source lead-intelligence platform.

The stable, reusable entry point is :mod:`contactharvester.api`::

    from contactharvester import api
    outcome = api.discover_contacts("AI companies Germany", max_sites=10)
"""

from . import api

__version__ = "2.0.0"
__all__ = ["api", "__version__"]
