from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkg_version

import falcon
import falcon.asgi
import httpx
from redis.asyncio import Redis

from iconomy.accounts.resources import (
    CurrentUserResource,
    CurrentUserRoleResource,
    MemberLookupResource,
)
from iconomy.accounts.service import AccountService
from iconomy.achievements.resources import AchievementsResource
from iconomy.admin.resources import (
    CommunityAnalysisResource,
    ManagedUserRoleResource,
    ManagedUsersResource,
)
from iconomy.admin.service import AdminService
from iconomy.api.health import LivenessResource, ReadinessResource
from iconomy.circulation.resources import (
    CirculationFeedResource,
    IntentStatusResource,
    SendResource,
    TransactionsResource,
)
from iconomy.circulation.sentiment import KeywordSentimentClassifier
from iconomy.circulation.service import CirculationService
from iconomy.config import Settings, get_settings
from iconomy.core.cache import create_redis
from iconomy.core.db import Database
from iconomy.core.errors import (
    AppError,
    handle_app_error,
    handle_http_error,
    handle_unexpected_error,
)
from iconomy.core.logging import configure_logging
from iconomy.core.middleware.authentication import AuthenticationMiddleware
from iconomy.core.middleware.lifespan import LifespanMiddleware
from iconomy.core.middleware.request_context import RequestContextMiddleware
from iconomy.core.preflight import check_startup_config
from iconomy.core.security.jwks import KeySource, RemoteKeySource
from iconomy.core.security.tokens import TokenVerifier
from iconomy.courses.resources import (
    CourseLessonsResource,
    CourseReviewResource,
    CoursesResource,
    CourseSubmissionsResource,
    CourseSubmitResource,
    MyCoursesResource,
)
from iconomy.courses.service import CourseService
from iconomy.distribution_codes.resources import (
    AdminDistributionCodesResource,
    RedeemDistributionCodeResource,
)
from iconomy.distribution_codes.service import DistributionCodeService
from iconomy.enrollments.resources import EnrollResource
from iconomy.enrollments.service import EnrollmentService
from iconomy.impact.resources import ImpactResource
from iconomy.impact.service import ImpactService
from iconomy.peacecoin import PeaceCoinAdapter, SignerService, build_adapter, build_signer
from iconomy.wallet.resources import CurrentWalletResource
from iconomy.wallet.service import WalletService

JWKS_TIMEOUT_SECONDS = 5.0


def _version() -> str:
    try:
        return pkg_version("usp-iconomy-api")
    except PackageNotFoundError:
        return "0.0.0-dev"


def create_app(
    settings: Settings | None = None,
    *,
    database: Database | None = None,
    redis: Redis | None = None,
    key_source: KeySource | None = None,
    peacecoin: PeaceCoinAdapter | None = None,
    signer: SignerService | None = None,
) -> falcon.asgi.App:
    settings = settings or get_settings()

    configure_logging(level=settings.log_level, pretty=settings.is_local)
    # Refuse unsafe staging/production configuration before creating clients
    # or the database engine. The worker applies the same guard at startup.
    check_startup_config(settings)

    database = database or Database(str(settings.database_url), echo=settings.database_echo)
    redis = redis or create_redis(str(settings.redis_url))

    http_client: httpx.AsyncClient | None = None
    if key_source is None:
        http_client = httpx.AsyncClient(timeout=JWKS_TIMEOUT_SECONDS)
        key_source = RemoteKeySource(
            settings.jwks_uri,
            client=http_client,
            cache_seconds=settings.oidc_jwks_cache_seconds,
        )

    verifier = TokenVerifier(
        keys=key_source,
        issuer=settings.issuer,
        audience=settings.oidc_audience,
        algorithms=settings.oidc_algorithms,
        leeway_seconds=settings.oidc_leeway_seconds,
    )
    signer = signer or build_signer(settings, database)
    peacecoin = peacecoin or build_adapter(settings, signer)
    accounts = AccountService(
        database,
        institutional_domain=settings.institutional_email_domain,
        peacecoin=peacecoin,
        welcome_grant_tokens=settings.welcome_grant_tokens,
        welcome_grant_email_allowlist=settings.welcome_grant_email_allowlist,
    )
    wallet = WalletService(database, accounts, peacecoin)
    circulation = CirculationService(database, peacecoin, KeywordSentimentClassifier())
    courses = CourseService(database, settings)
    enrollments = EnrollmentService(database, peacecoin)
    admin = AdminService(database, peacecoin)
    distribution_codes = DistributionCodeService(database)
    impact = ImpactService(database)

    app = falcon.asgi.App(
        middleware=[
            RequestContextMiddleware(),
            AuthenticationMiddleware(verifier),
            LifespanMiddleware(database, redis, http_client=http_client),
        ]
    )
    app.req_options.strip_url_path_trailing_slash = True

    app.add_error_handler(Exception, handle_unexpected_error)
    app.add_error_handler(falcon.HTTPError, handle_http_error)
    app.add_error_handler(AppError, handle_app_error)

    app.add_route("/health/live", LivenessResource())
    app.add_route(
        "/health/ready",
        ReadinessResource(database, redis, version=_version()),
    )

    app.add_route("/auth/me", CurrentUserResource(accounts))
    app.add_route("/auth/me/role", CurrentUserRoleResource(accounts))
    app.add_route("/members/by-email/{email}", MemberLookupResource(accounts))
    app.add_route("/wallet/me", CurrentWalletResource(wallet))
    app.add_route("/circulation", CirculationFeedResource(circulation))
    app.add_route("/circulation/transactions", TransactionsResource(circulation, accounts))
    app.add_route("/circulation/send", SendResource(circulation, accounts))
    app.add_route("/circulation/intents/{intent_id}", IntentStatusResource(circulation, accounts))
    app.add_route("/courses", CoursesResource(courses, accounts))
    app.add_route("/courses/mine", MyCoursesResource(courses, accounts))
    app.add_route("/courses/submissions", CourseSubmissionsResource(courses, accounts))
    app.add_route("/courses/{course_id}/submit", CourseSubmitResource(courses, accounts))
    app.add_route("/courses/{course_id}/review", CourseReviewResource(courses, accounts))
    app.add_route("/courses/{course_id}/lessons", CourseLessonsResource(courses, accounts))
    app.add_route("/courses/{course_id}/enroll", EnrollResource(enrollments, accounts))
    app.add_route("/achievements", AchievementsResource(database, accounts))
    app.add_route("/impact", ImpactResource(impact, accounts))
    app.add_route("/admin/community", CommunityAnalysisResource(admin, accounts))
    app.add_route("/admin/users", ManagedUsersResource(admin, accounts))
    app.add_route(
        "/admin/distribution-codes", AdminDistributionCodesResource(distribution_codes, accounts)
    )
    app.add_route(
        "/distribution-codes/redeem", RedeemDistributionCodeResource(distribution_codes, accounts)
    )
    app.add_route("/admin/users/{user_id}/role", ManagedUserRoleResource(admin, accounts))

    return app
