"""Entry point:  python -m remas.run <role> --id <replica-id>

Roles: topology | routing | resilience | intent | green | flowbuilder
"""
import argparse
import logging
import os

ROLES = {
    "topology": ("remas.services.topology_learning", "TopologyLearning"),
    "routing": ("remas.agents.routing_agent", "RoutingAgent"),
    "resilience": ("remas.agents.resilience_agent", "ResilienceAgent"),
    "intent": ("remas.agents.intent_agent", "IntentAgent"),
    "green": ("remas.agents.green_agent", "GreenAgent"),
    "flowbuilder": ("remas.agents.flowbuilder_agent", "FlowBuilder"),
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("role", choices=sorted(ROLES))
    ap.add_argument("--id", default=None, help="replica id, e.g. flowbuilder-a (lowest id leads first)")
    a = ap.parse_args()
    logging.basicConfig(level=os.environ.get("REMAS_LOG", "INFO"),
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    mod, cls = ROLES[a.role]
    import importlib
    agent = getattr(importlib.import_module(mod), cls)(a.id or "%s-a" % a.role)
    agent.run()


if __name__ == "__main__":
    main()
