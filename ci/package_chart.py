"""Package helm/oan-da-services with this build's image, and publish that archive to oan-helm.

Run by the Jenkins stages "Package chart" and "Publish chart" of every develop and staging build:

    package_chart.py version   prints the chart version, which is also the image tag of the build:
                               <__version__ of da_services>-<branch>.<BUILD_NUMBER>, e.g. 0.0.1-develop.57 or 0.0.1-staging.58
    package_chart.py package   writes built-chart/oan-da-services-<version>.tgz
    package_chart.py promote   staging only: the develop chart of this source tree with its image also tagged <version>-staging.N
    package_chart.py publish   adds that archive to repository/<branch>/ of oan-helm (develop or staging)
    package_chart.py gateway-package   writes built-gateway-chart/oan-da-services-gateway-<version>.tgz, the routes chart
                               of apisix/k8s, with the version of the build
    package_chart.py gateway-publish   adds that archive to repository/<branch>/ of oan-helm
    package_chart.py release-uat   main only: opens the oan-helm pull request that points UAT at the release candidate

On main every action is the one of oan-helm's scripts/ci/app_chart.py, with RELEASE_CANDIDATE below: the version is
<version>-rc.<BUILD_NUMBER>, promote takes the staging chart of this source tree, and publish adds it to repository/staging/.

The Chart.yaml annotations and the publisher come from scripts/ci of oan-helm, so this chart is listed like the registry
charts. The version is 0.0.1-develop.N, which publish_chart.py sends to repository/develop/. The chart keeps its frappe-service dependency vendored in helm/oan-da-services/charts,
so, unlike the registry charts, nothing is downloaded.

version needs BRANCH_NAME (develop) and BUILD_NUMBER. package needs IMAGE_REPOSITORY (registry/repository, no tag), IMAGE_TAG, SOURCE_COMMIT, BRANCH_NAME and COMMIT_SUBJECT.
publish needs GH_TOKEN with push access to oan-helm. DRY_RUN=1 publishes nothing. Standard library only.

Exit codes: 0 done (or already published by an earlier run of this commit), 1 failure, 3 no credential.
"""

import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHART = "oan-da-services"
GATEWAY_CHART = "oan-da-services-gateway"
RELEASE = "da-services"
NAMESPACE = "da-app"
OAN_HELM_SLUG = "Centre-for-Open-Societal-Systems/oan-helm"
OAN_HELM = "https://github.com/%s.git" % OAN_HELM_SLUG
ALREADY_PUBLISHED = 4
OUTPUT = ROOT / "built-chart"
GATEWAY_OUTPUT = ROOT / "built-gateway-chart"
# main only: config of oan-helm's scripts/ci/app_chart.py.
RELEASE_CANDIDATE = {
	"chart": CHART,
	"source_repository": "Centre-for-Open-Societal-Systems/oan_da_app_services",
	"release_namespace": NAMESPACE,
	"version": {"file": "da_services/__init__.py", "pattern": r'(?m)^__version__ = "(\d+\.\d+\.\d+)"$'},
	"promote": {"release_name": RELEASE, "release_namespace": NAMESPACE},
	"gateway": {
		"chart": GATEWAY_CHART,
		"source": "apisix/k8s",
		"release_name": "da-services-gateway",
		"values_overlay": "helm/environments/uat/%s.yaml" % GATEWAY_CHART,
	},
	"release_candidate": {
		"values_overlay": "helm/environments/uat/%s.yaml" % CHART,
		"gateway_values_overlay": "helm/environments/uat/%s.yaml" % GATEWAY_CHART,
		"install": "Then run environments/ati/install/da-app.sh for ONLY=da-services and ONLY=da-services-gateway from an "
		"up-to-date oan-helm main.",
	},
}


def run(command, cwd=None, env=None):
	return subprocess.run(
		command, cwd=str(cwd or ROOT), env=env, check=True, stdout=subprocess.PIPE, text=True
	).stdout


def fetch_publisher(work):
	"""scripts/ci of oan-helm main, without its repository/ archives."""
	target = work / "oan-helm"
	run(["git", "clone", "--quiet", "--depth", "1", "--filter=blob:none", "--sparse", OAN_HELM, str(target)])
	run(["git", "sparse-checkout", "set", "scripts/ci"], cwd=target)
	return target / "scripts/ci"


def load_generic(work):
	scripts = fetch_publisher(work)
	sys.path.insert(0, str(scripts))
	import package_chart as generic  # oan-helm's, fetched above

	return generic


def release_candidate(argv, env, work):
	"""main: the same steps as every other application repository, kept in oan-helm."""
	sys.path.insert(0, str(fetch_publisher(work)))
	import app_chart  # oan-helm's, fetched above

	return app_chart.main(RELEASE_CANDIDATE, ROOT, argv=argv, env=env)


def app_version():
	match = re.search(
		r'(?m)^__version__ = "(\d+\.\d+\.\d+)"$',
		(ROOT / "da_services" / "__init__.py").read_text(encoding="utf-8"),
	)
	if not match:
		raise ValueError('no __version__ = "N.N.N" in da_services/__init__.py')
	return match.group(1)


def chart_version(env):
	"""<__version__>-<branch>.<BUILD_NUMBER>, a version publish_chart.py puts in repository/<branch>/."""
	if env["BRANCH_NAME"] not in ("develop", "staging"):
		raise ValueError("only develop and staging package the chart, not %s" % env["BRANCH_NAME"])
	return "%s-%s.%s" % (app_version(), env["BRANCH_NAME"], env["BUILD_NUMBER"])


def version_build(env, work):
	print(chart_version(env))
	return 0


def package_build(env, work):
	generic = load_generic(work)
	version = chart_version(env)
	if env["IMAGE_TAG"] != version:
		raise ValueError("image tag %s is not the chart version %s" % (env["IMAGE_TAG"], version))
	chart = work / CHART
	shutil.copytree(str(ROOT / "helm" / CHART), str(chart))
	values = chart / "values.yaml"
	values.write_text(
		generic.set_image(
			values.read_text(encoding="utf-8"), "frappe.image", env["IMAGE_REPOSITORY"], env["IMAGE_TAG"]
		),
		encoding="utf-8",
	)
	metadata = chart / "Chart.yaml"
	metadata.write_text(
		generic.annotate(
			metadata.read_text(encoding="utf-8"),
			{
				"oan.org/source-repository": "Centre-for-Open-Societal-Systems/oan_da_app_services",
				"oan.org/source-commit": env["SOURCE_COMMIT"],
				"oan.org/source-subject": env.get("COMMIT_SUBJECT", "")[:200],
				"oan.org/release-name": "da-services",
				"oan.org/release-namespace": "da-app",
				"oan.org/values-overlay": "helm/environments/%s/%s.yaml" % (deploy_env(env), CHART),
			},
		),
		encoding="utf-8",
	)
	shutil.rmtree(str(OUTPUT), ignore_errors=True)
	OUTPUT.mkdir()
	run(["helm", "package", str(chart), "--version", version, "--destination", str(OUTPUT)])
	print("packaged %s-%s.tgz" % (CHART, version))
	return 0


def gateway_package_build(env, work):
	"""apisix/k8s as a chart of its own: the routes, versioned like the app chart and annotated with this commit."""
	generic = load_generic(work)
	version = chart_version(env)
	chart = work / GATEWAY_CHART
	shutil.copytree(str(ROOT / "apisix" / "k8s"), str(chart))
	metadata = chart / "Chart.yaml"
	metadata.write_text(
		generic.annotate(
			metadata.read_text(encoding="utf-8"),
			{
				"oan.org/source-repository": "Centre-for-Open-Societal-Systems/oan_da_app_services",
				"oan.org/source-commit": env["SOURCE_COMMIT"],
				"oan.org/source-subject": env.get("COMMIT_SUBJECT", "")[:200],
				"oan.org/release-name": "da-services-gateway",
				"oan.org/release-namespace": "da-app",
				"oan.org/values-overlay": "helm/environments/%s/%s.yaml" % (deploy_env(env), GATEWAY_CHART),
			},
		),
		encoding="utf-8",
	)
	shutil.rmtree(str(GATEWAY_OUTPUT), ignore_errors=True)
	GATEWAY_OUTPUT.mkdir()
	run(["helm", "package", str(chart), "--version", version, "--destination", str(GATEWAY_OUTPUT)])
	print("packaged %s-%s.tgz" % (GATEWAY_CHART, version))
	return 0


def deploy_env(env):
	return {"develop": "dev", "staging": "staging"}[env["BRANCH_NAME"]]


def retag(promote, repository, source_tag, tag):
	"""Add `tag` to the ECR image that has `source_tag`.

	The manifest is the same, so the image cannot change."""
	found = promote.ECR.match(repository)
	if found is None:
		raise ValueError("%s is not an ECR repository" % repository)
	base = ["aws", "ecr", "--region", found.group("region")]
	name = ["--repository-name", found.group("name")]
	manifest = promote.run(
		[
			*base,
			"batch-get-image",
			*name,
			"--image-ids",
			"imageTag=" + source_tag,
			"--query",
			"images[0].imageManifest",
			"--output",
			"text",
		]
	).rstrip("\n")
	if not manifest or manifest == "None":
		raise ValueError("%s has no image tagged %s" % (repository, source_tag))
	result = subprocess.run(
		[*base, "put-image", *name, "--image-tag", tag, "--image-manifest", manifest],
		capture_output=True,
		text=True,
	)
	if result.returncode and "ImageAlreadyExistsException" not in result.stderr:
		raise ValueError("%s: could not add tag %s: %s" % (repository, tag, result.stderr.strip()[:300]))


def promote_build(env, work):
	"""staging: the develop chart built from this very source tree, its image also tagged with the staging version.

	Nothing is rebuilt: staging only runs what develop built.
	Needs the aws CLI with ECR access; DRY_RUN=1 tags nothing.
	"""
	load_generic(work)  # puts oan-helm's scripts/ci on sys.path
	import package_chart as generic
	import promote_chart as promote  # oan-helm's, fetched above

	version = chart_version(env)
	if env["IMAGE_TAG"] != version:
		raise ValueError("image tag %s is not the chart version %s" % (env["IMAGE_TAG"], version))
	tree = run(["git", "rev-parse", "HEAD^{tree}"]).strip()
	source = promote.channel()
	index = urllib.request.urlopen(source + "index.yaml", timeout=60).read().decode("utf-8")

	def tree_of(commit):
		result = subprocess.run(
			["git", "rev-parse", "--verify", "--quiet", commit + "^{tree}"],
			cwd=str(ROOT),
			stdout=subprocess.PIPE,
			stderr=subprocess.DEVNULL,
			text=True,
		)
		return result.stdout.strip() if result.returncode == 0 else None

	entry = promote.built_from_tree(promote.index_entries(index, CHART), tree, tree_of)
	archive = work / "develop.tgz"
	promote.download("%s%s-%s.tgz" % (source, CHART, entry["version"]), archive, entry["digest"])
	with tarfile.open(str(archive)) as bundle:
		bundle.extractall(str(work))
	chart = work / CHART
	print("%s:%s -> %s" % (env["IMAGE_REPOSITORY"], entry["version"], version))
	if env.get("DRY_RUN") != "1":
		retag(promote, env["IMAGE_REPOSITORY"], entry["version"], version)
	values = chart / "values.yaml"
	values.write_text(
		generic.set_image(
			values.read_text(encoding="utf-8"), "frappe.image", env["IMAGE_REPOSITORY"], version
		),
		encoding="utf-8",
	)
	metadata = chart / "Chart.yaml"
	text = re.sub(
		r"(?m)^\s*oan\.org/(source-commit|source-subject|release-name|release-namespace|values-overlay):.*\n",
		"",
		metadata.read_text(encoding="utf-8"),
	)
	metadata.write_text(
		generic.annotate(
			text,
			{
				"oan.org/promoted-from": entry["version"],
				"oan.org/source-commit": env["SOURCE_COMMIT"],
				"oan.org/source-subject": env.get("COMMIT_SUBJECT", "")[:200],
				"oan.org/release-name": RELEASE,
				"oan.org/release-namespace": NAMESPACE,
				"oan.org/values-overlay": "helm/environments/staging/%s.yaml" % CHART,
			},
		),
		encoding="utf-8",
	)
	shutil.rmtree(str(OUTPUT), ignore_errors=True)
	OUTPUT.mkdir()
	run(["helm", "package", str(chart), "--version", version, "--destination", str(OUTPUT)])
	print("packaged %s-%s.tgz" % (CHART, version))
	return 0


def published_commit(env, name, chart=CHART):
	"""oan.org/source-commit of the archive already in repository/<channel>/ of oan-helm, or None."""
	request = urllib.request.Request(
		"https://api.github.com/repos/%s/contents/repository/%s/%s"
		% (OAN_HELM_SLUG, env["BRANCH_NAME"], name),
		headers={
			"Accept": "application/vnd.github.raw",
			"Authorization": "Bearer " + env.get("GH_TOKEN", ""),
		},
	)
	try:
		with urllib.request.urlopen(request) as response:
			data = response.read()
		with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
			text = archive.extractfile("%s/Chart.yaml" % chart).read().decode("utf-8")
	# `as` keeps the parentheses: ruff targets py314 and would drop them without it, which the
	# python3 on the Jenkins agent may not parse.
	except (OSError, KeyError, tarfile.TarError) as _error:
		return None
	match = re.search(r"oan\.org/source-commit: *\"?([0-9a-f]{7,40})", text)
	return match.group(1) if match else None


def publish_build(env, work, output=OUTPUT, chart=CHART):
	if env.get("DRY_RUN") != "1" and not env.get("GH_TOKEN"):
		print("FAIL: no GitHub credential: the chart was not published.")
		return 3
	archives = sorted(output.glob("*.tgz"))
	if len(archives) != 1:
		raise ValueError("expected the one archive of this build in %s" % output)
	scripts = fetch_publisher(work)
	result = subprocess.run([sys.executable, str(scripts / "publish_chart.py"), str(archives[0])], env=env)
	if result.returncode == ALREADY_PUBLISHED:
		# Build numbers can repeat (job recreated), so a taken version is only fine if it holds this commit.
		if published_commit(env, archives[0].name, chart) == env["SOURCE_COMMIT"]:
			print("%s was published by an earlier run of this commit." % archives[0].name)
			return 0
		print(
			"FAIL: %s is already published for another commit; the chart was not published."
			% archives[0].name
		)
		return 1
	return result.returncode


def gateway_publish_build(env, work):
	return publish_build(env, work, GATEWAY_OUTPUT, GATEWAY_CHART)


def main(argv=None, env=None):
	argv = sys.argv[1:] if argv is None else argv
	env = dict(os.environ if env is None else env)
	actions = {
		"version": version_build,
		"package": package_build,
		"promote": promote_build,
		"publish": publish_build,
		"gateway-package": gateway_package_build,
		"gateway-publish": gateway_publish_build,
	}
	work = Path(tempfile.mkdtemp(prefix="da-services-chart-"))
	try:
		if env.get("BRANCH_NAME") == "main":
			return release_candidate(argv, env, work)
		if len(argv) != 1 or argv[0] not in actions:
			print("usage: package_chart.py version|package|promote|publish|gateway-package|gateway-publish")
			return 1
		return actions[argv[0]](env, work)
	except (KeyError, ValueError, OSError, subprocess.CalledProcessError) as error:
		print("FAIL: %s: %s" % (error.__class__.__name__, error))
		return 1
	finally:
		shutil.rmtree(str(work), ignore_errors=True)


if __name__ == "__main__":
	sys.exit(main())
