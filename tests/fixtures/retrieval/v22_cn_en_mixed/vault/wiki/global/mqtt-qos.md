# MQTT QoS Delivery

The sample gateway publishes telemetry to MQTT with QoS 1. The broker may deliver a message more than once, so consumers deduplicate by message ID. The default broker port is 1883.
