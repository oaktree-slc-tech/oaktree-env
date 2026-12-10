# Oak-Tree Development Environment
This repository contains configuration, integration, and deployment resources to support the development of Oak-Tree technical systems including Acorn, Root, and [Sonador](https://sonador.oak-tree.tech). It provides a set of integrated container images showing how the technologies work together and are able to provide a development environment for [data systems](https://www.oak-tree.tech/blog/big-data-lab-environment) and [MedTech applications](https://sonador.oak-tree.tech).

<img src="https://s3.us-east-005.dream.io/acorn8/documents/sonador.platform-components-long.svg" alt="Oak-Tree development environment." width="50%" align="right" />

#### Technologies

Data platform:
* **[MinIO](https://min.io/)**: S3 compatible storage
* **[Kafka](https://kafka.apache.org/)**: distributed streaming platform
* **[PostgreSQL](https://www.postgresql.org/)**: highly performant and scalable storage for relational data
* **[JupyterLab](https://jupyter.org/)**: web-based interactive development environment for data and code

MedTech:
* **[Sonador](https://sonador.oak-tree.tech)**: open source cloud platform for medical imaging visualization and research
  - OHIF: extensible DICOM viewer platform written in JavaScript
* **[Orthanc](https://www.orthanc-server.com/)**: light-weight and extensible PACS server which provides a REST and DICOMweb interface for medical image management.
	- [S3 Storage Plugin](https://code.oak-tree.tech/oak-tree/medical-imaging/orthanc-s3)
	- PostgreSQL Plugin
	- (optional) [Advanced Authentication Plugin](https://orthanc.uclouvain.be/book/plugins/authorization.html)

Data infrastructure:
* **[Airflow](https://airflow.apache.org/)**: open source orchestration and ETL platform for managing data workflows
* [RabbitMQ](https://www.rabbitmq.com/): AMQP messaging broker and management console
* [etcd](https://etcd.io/): distributed key-value store used by cluster computing systems to manage and coordinate state

#### Repository Contents
The contents of the repository are organized into subfolders and provide:

* **Docker Compose manifests** that can be used to deploy the the components of a development environment can be found with the `compose` folder. 
* **Kubernetes manifests** that are appropriate for the deploymenmt of the pieces to staging or production clusters can be found in the `k8s` folder.
* **Sample configuration** for Acorn, Orthanc, Sonador, Airflow, and NGINX are available in the `config` folder. _Note: This environment includes CORS options for Sonador and NGINX._

**Getting Started Tutorial.** Tutorials which describes the capabilities of the environment, architecture, and how to get started with general "data" development (as well as more specific "medical imaging" configurations) are available from the [Oak-Tree website](https://www.oak-tree.tech/blog).

Data platform:
* [Part 1: A Docker Based Lab for Data Development](https://www.oak-tree.tech/blog/big-data-lab-environment). Introduces the components of the environment, and how it is able to support the development of data driven applications.
* [Part 2: Hello Kafka](https://www.oak-tree.tech/blog/big-data-kafka). Introduces Kafka and how to interface with it from the JupyterLab application.
* [Part 3: First Steps with JupyterLab](https://www.oak-tree.tech/blog/first-steps-jupyter). Showcases the capabilities of JupyterLab and describes how it can be used within the Oak-Tree environment to interact with other services in the environment.

MedTech:
* [Getting Started with Sonador](https://www.oak-tree.tech/blog/sonador-quickstart). Sonador is an open source cloud platform for medical imaging visualization and research. This article shows you how to get started using the Sonador Development Environment.


### Docker Compose Manifests
Multiple `docker-compose` scripts are included so that it is possible to deploy the components of the environment in different configurations. All manifests can be found within the the `compose` subfolder of the repository.

Core data platform:
* `core.yaml`. Core services of the environment providing object storage and streaming: MinIO, ZooKepper, and Kafka.
* `jupyterlab-gpu.yaml`. Jupyter with Sonador/Orthanc client libraries installed.

MedTech:
* `sonador.yaml`. Sonador and the PostgreSQL database instance.
  - Requires: `core.yaml`
* `pacs-secure.yaml`. Orthanc with Sonador security/authorization layer enabled. Includes NGINX proxy for Orthanc which injects CORS headers. _This is required if you will be using the OHIF viewer instance provided by Sonador._
  - Requires: `core.yaml` and `sonador.yaml`

Data infrastructure (ETL):
* `message-broker.yaml`. RabbitMQ message broker (with management plugin).
* `airflow-etl.yaml`. Airflow with Sonador/Orthanc client libraries installed. 
  - Requires: `core.yaml`, `message-broker.yaml`, `sonador.yaml`, `pacs-secure.yaml`
  - **IMPORTANT**: SSO for Airflow is provided by Sonador and requires additional configuration. Refer to `README.md` in `docker/airflow` for additional information.
* `airflow-ai.yaml`. Airflow with Sonador/Orthanc client libraries and [Total Segmentator](https://github.com/wasserth/TotalSegmentator) (an open source solution which supports full body segmentation) installed.
  - Requires: `core.yaml`, `message-broker.yaml`, `sonador.yaml`, `pacs-secure.yaml`
  - When running Total Segmentator pipelines, at least 6GB of system RAM is required. Under the default configuration, Total Segmentator is configured to use CPU inference.
  - **IMPORTANT**: SSO for Airflow is provied by Sonador. Refer to `README.md` in `docker/airflow`.
* `mlflow-tracking.yaml`. MLflow experiment tracking server backed by PostgreSQL and MinIO object storage.
  - Requires: `core.yaml`, `sonador.yaml`
  - **IMPORTANT**: SSO and API token validation for MLflow are provided by Sonador and require additional configuration. Refer to `README.md` in `docker/mlflow` for additional information.


### Quickstart
A minimal container environment which includes MinIO, Orthanc, Sonador, Kafka, and a web proxy can be started using the command below (run from the root of the repository):

```bash
docker-compose -f compose/core.yaml -f compose/pacs-secure.yaml -f compose/sonador.yaml up -d
```

The `up` command will download the images (if not already present), create, and start container instances for each of the required components of the environment.

In order to access the web interface of Sonador, you need to add the following lines to the `/etc/hosts` configuration of the machine.

```text
# Sonador DNS for ipv4 & ipv6
::1 object-storage orthanc imaging
::1 imaging.local
127.0.0.1 object-storage orthanc imaging
127.0.0.1 imaging.local
```

The Sonador web application can be accessed via `http://imaging.local:8070`. The username/password for the environment are:

```yaml
url: "http://imaging.local:8070"
username: "dev01"
password: "sonador@development-env"
```

#### DNS
To access the systems from the local environment, the following lines need to be added to the `/etc/hosts` file of the development machine to allow for traffic to resolve correctly:

*Windows 10 `/etc/hosts` file is located at `C:\Windows\System32\drivers\etc\hosts`*

```text
# Sonador DNS for ipv4 & ipv6
::1 object-storage orthanc imaging
::1 imaging.local
127.0.0.1 object-storage orthanc imaging
127.0.0.1 imaging.local
```

The Sonador and OHIF viewer instance should be accessed using the `imaging.local` domain.

#### Manage Environment
Once running, the containers can be managed individually (or as smaller groups). The command belows, for example, could be used to manage the Sonador web application:

```bash
# Stop the Sonador web application
docker-compose -f compose/sonador.yaml stop

# Start the Sonador web application
docker-compose -f compose/sonador.yaml start

# Reload the Sonador web application
docker-compose -f compose/sonador.yaml restart
```


### GPU 
The JupyterLab container has GPU support included in the runtime, which can be used through the `compose/jupyterlab-gpu.yaml` manifest.


### Sonador Web Application or Orthanc Development
If you need to make changes to the Sonador web application or to Orthanc, it is often easier to create a local development instance which runs under the Django development server. This container images in this repository can be used as an application runtime with a local copy of the source code, allowing you to make changes in your IDE and restart the container images to re-load the application. The `sonador.yaml` and `pacs-secure.yaml` contain commented volume mounts that can help facilitate this configuration.

To utilize the development configuration in the manifests:
1. Check out the source codes to a `src` subfolder in this repository.
2. Uncomment the volume mount lines in the deployment manifest
3. Restart the container instances


### Sonador SSO
The Sonador platform includes support for Single Sign On via the OpenID Connect protocol, and can be used for authentication for Sonador (and by extension Orthanc) and Airflow. Integrated applications, such as Airflow, are able to use Data Services to handle authentication and authorization.

#### Airflow
In the `docker/airflow` subfolder of the repository, instructions can be found on how to configure Airflow for SSO with Sonador. The two Airflow configurations in the `compose` subfolder of this repository are configured to use Sonador dataservices for access. Roles are dynamically taken from the Sonador user account.

#### MLflow
In the `docker/mlflow` subfolder of the repository, instructions can be found on how to configure MLflow for SSO with Sonador. The MLflow configuration in the `compose` subfolder is configured to use a Sonador data service (`mlflow`) for browser SSO and for validation of Sonador API tokens on the MLflow REST API.


## Integration Guides

Platform engineering:
* [Deferred Resource Deletion: Configuration and Rollout](config/orthanc/deferred-deletion.md). The configuration keys, example configurations for each supported storage plugin, deployment checks, the rollout order, how to disable each part, and the alerts (`monitoring/deferred-deletion/`) of deferred resource deletion and storage reconciliation.
* [Airflow Remote Logging Using S3 Object Storage](https://www.oak-tree.tech/blog/airflow-remote-logging-s3). When running in cloud or container orchestration environments, the default logging configuration for Airflow can result in data loss. This article describes how to configure remote logging to S3 compatible storage.

Security and identity:
* [Configuring MinIO for OpenID Connect Based Single Sign On](https://www.oak-tree.tech/blog/minio-oauth2-acorn). MinIO supports OpenID Connect for Single Sign On. In this article we'll look at how to configure MinIO to work with Oak-Tree Acorn as an identity provider.

