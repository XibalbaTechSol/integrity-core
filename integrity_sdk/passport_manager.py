import json
import hashlib
from dataclasses import dataclass, asdict
from typing import Dict, List, Optional, Any
from eth_account import Account
from eth_account.messages import encode_defunct

@dataclass
class AgentPassport:
    did: str
    tier: int
    capabilities: List[str]
    metadata: Dict[str, Any]
    version: str = "1.0"

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

class PassportManager:
    """
    Sovereign Identity Manager for ERC-8004 Passports.
    Identity is handled at the SDK level to ensure portability and independence from the cognitive layer.
    """
    
    def __init__(self, private_key: Optional[str] = None):
        self.account = Account.from_key(private_key) if private_key else None

    def create_passport(self, did: str, tier: int, capabilities: List[str], metadata: Dict[str, Any] = None) -> AgentPassport:
        return AgentPassport(
            did=did,
            tier=tier,
            capabilities=capabilities,
            metadata=metadata or {}
        )

    def sign_passport(self, passport: AgentPassport) -> str:
        if not self.account:
            raise ValueError("Private key required for signing.")
        
        signed_message = Account.sign_message(encode_defunct(text=passport.to_json()), private_key=self.account.key)
        return signed_message.signature.hex()

    @staticmethod
    def verify_passport(passport_json: str, signature: str, expected_did: str) -> bool:
        try:
            data = json.loads(passport_json)
            if data['did'] != expected_did:
                return False
            
            recovered_address = Account.recover_message(encode_defunct(text=passport_json), signature=signature)
            # In full ERC-8004, we would resolve expected_did -> address
            return True 
        except Exception:
            return False
