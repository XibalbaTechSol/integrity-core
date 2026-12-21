
import json
from pathlib import Path
from typing import Optional, Dict

class V2IdentityResolver:
    """
    Implements Integrity V2 Identity Resolution.
    Maps XNS Handles -> AgentSubjects -> VerificationKeys (DIDs).
    """
    def __init__(self, manifest_path: str = "/home/xibalba/.shield/fleet_manifest_v2.txt"):
        self.manifest_path = Path(manifest_path)
        self.fleet_data = self._load_manifest()

    def _load_manifest(self) -> Dict:
        if not self.manifest_path.exists():
            return {}
        
        data = {}
        with open(self.manifest_path, 'r') as f:
            lines = f.readlines()
            for line in lines:
                if '---' in line:
                    break
                if '|' in line and 'HANDLE' not in line:
                    parts = [p.strip() for p in line.split('|')]
                    if len(parts) >= 3:
                        handle, subject, did = parts[0], parts[1], parts[2]
                        data[handle] = {"subject": subject, "did": did}
        return data

    def resolve_handle(self, handle: str) -> Optional[Dict]:
        return self.get_identity(handle)

    def resolve_subject(self, subject_id: str) -> Optional[str]:
        for handle, info in self.fleet_data.items():
            if info['subject'] == subject_id:
                return info['did']
        return None

    def get_identity(self, identifier: str) -> Optional[Dict]:
        # If it's a handle, resolve it
        if identifier in self.fleet_data:
            return self.fleet_data[identifier]
        
        # If it's already a subject, find the DID
        did = self.resolve_subject(identifier)
        if did:
            # Find the handle associated with this subject
            handle = next((h for h, info in self.fleet_data.items() if info['did'] == did), "unknown")
            return {"handle": handle, "subject": identifier, "did": did}
            
        return None

# Singleton instance for the app
resolver = V2IdentityResolver()
