ACCOUNT_ADMIN_USERNAME = "corn"


def is_account_admin(user):
    return (
        user.is_active
        and user.is_staff
        and user.is_superuser
        and user.get_username() == ACCOUNT_ADMIN_USERNAME
    )
