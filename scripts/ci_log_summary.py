"""Parse exact CI terminal summaries without dropping unittest's plain OK."""
import re

PREFIX = re.compile(r'^\d{4}-\d\d-\d\dT[0-9:.]+Z\s+')
SUMMARY = re.compile(r'(?:Ran \d+ tests? in [0-9.]+s|OK(?: \([^\r\n]+\))?'
                     r'|FAILED \([^\r\n]+\)|# tests \d+|# fail \d+)')


def summary_lines(body):
    result = []
    for line in body.splitlines():
        line = PREFIX.sub('', line).strip()
        if SUMMARY.fullmatch(line):
            result.append(line)
    return result


def release_proofs(body, commit):
    if not re.fullmatch('[0-9a-f]{40}', commit):
        raise ValueError('Full commit SHA required.')
    images = set()
    registry = set()
    for image, sha in re.findall(r'Exported tested runtime image (sha256:[0-9a-f]{64}); commit ([0-9a-f]{40})\.', body):
        if sha == commit:
            images.add(image)
    for reference, image, sha in re.findall(r'Published and downloaded tested image '
            r'(ghcr\.io/[a-z0-9_./-]+@sha256:[0-9a-f]{64}); image (sha256:[0-9a-f]{64}); '
            r'commit ([0-9a-f]{40})\.', body):
        if sha == commit:
            registry.add((reference, image))
            images.add(image)
    if len(images) > 1 or len(registry) > 1:
        raise ValueError('Conflicting release provenance in logs.')
    result = {}
    if images:
        result['tested_runtime_image_id'] = next(iter(images))
    if registry:
        result['registry_image_reference'], _ = next(iter(registry))
        result['registry_download_verified'] = True
    return result
