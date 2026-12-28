#include <drogon/drogon.h>

#include "GatewayRoutes.h"
#include "common/GatewayConfig.h"

int main() {
    const auto config = GatewayConfig::fromEnv();
    drogon::app().loadConfigJson(config.toDrogonConfigJson());
    gateway::registerRoutes(config);
    drogon::app().run();
    return 0;
}
