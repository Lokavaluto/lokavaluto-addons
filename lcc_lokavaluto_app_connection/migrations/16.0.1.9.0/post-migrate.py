import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """Favorites are now set on wallets: keep those set on partners.

    Each partner a user marked as favorite gives a favorite mark to all
    of its wallets, so that nobody loses a favorite. The partner marks
    are left as they are.
    """
    if not version:
        return
    cr.execute(
        """
        INSERT INTO wallet_favorite_user_rel (wallet_id, user_id)
        SELECT wallet.id, favorite.user_id
          FROM partner_favorite_user_rel favorite
          JOIN res_wallet wallet ON wallet.partner_id = favorite.partner_id
        ON CONFLICT DO NOTHING
        """
    )
    _logger.info("%d partner favorites copied to wallets", cr.rowcount)
